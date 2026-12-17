import os
import uuid
import logging
import json
import shutil
import sqlite3
import pandas as pd
import numpy as np
from ftfy import fix_encoding
from ftfy import guess_bytes
from glob import glob
from mojadata import cleanup
from mojadata.util import ogr
from mojadata.util import gdal
from mojadata.util.validationhelper import ValidationHelper
from mojadata.util.gdalhelper import GDALHelper
from mojadata import config as gdal_config
from mojadata.layer.layer import Layer
from mojadata.layer.attribute import Attribute
from mojadata.layer.rasterlayer import RasterLayer


class VectorLayer(Layer):
    '''
    Defines a vector layer to be converted to the Flint tile/block/cell format.
    Can either be converted with an attribute table (the default), or in "raw"
    format using a single attribute's values where the pixel value is the exact
    attribute value.

    :param name: the name of the layer
    :type name: str
    :param path: the path to the input vector file
    :type path: str
    :param attributes: the attributes from the input vector to include
    :type attributes: list of :class:`.Attribute`
    :param raw: [optional] convert in raw mode, where the pixel value is the
        value of a single attribute; default is to use an attribute table
    :type raw: bool
    :param nodata_value: [optional] the nodata value for the output layer;
        defaults to -1
    :type nodata_value: int
    :data_type: [optional] the data type of the output layer; default is to
        detect the appropriate data type
    :type data_type: gdal.GDT_*
    :param layer: [optional] the name of the layer, if the input file is in a
        multi-layer format like GDB
    :param date: [optional] the date the layer applies to - mainly for use with
        :class:`.DiscreteStackLayer`
    :type date: :class:`.date`
    :param tags: [optional] metadata tags describing the layer
    :type tags: list of str
    :param allow_nulls: [optional] allow null values in the attribute table
    :type allow_nulls: bool
    :param all_touched: [optional] if True, even if a pixel is majority nodata,
        pick the majority non-nodata value; default False
    :type all_touched: bool
    :param extended_attributes: [optional] a table of extended attributes to
        inner join to the attributes in the vector layer. The columns that are
        common to both the extended attribute table and the vector layer are
        used as the join key
    :type extended_attributes: :class:`pandas.DataFrame`
    '''

    def __init__(self, name, path, attributes, raw=False, nodata_value=None,
                 data_type=None, layer=None, date=None, tags=None, allow_nulls=False,
                 all_touched=False, extended_attributes=None):
        super(self.__class__, self).__init__()
        ValidationHelper.require_path(path)
        attributes = [attributes] if isinstance(attributes, Attribute) else attributes
        self._name = name
        self._data_type = gdal.GetDataTypeByName(data_type) if isinstance(data_type, str) else data_type
        self._nodata_value = nodata_value
        self._path = os.path.abspath(path) if not path.startswith("PG:") else path
        self._layer = layer
        self._raw = raw
        self._date = date
        self._id_attribute = "value_id" if not raw else attributes[0].name
        self._attribute_table = {}
        self._tags = tags or []
        self._allow_nulls = allow_nulls
        self._attributes = attributes
        self._all_touched = all_touched
        self._extended_attributes = extended_attributes
        self._base_ogr2ogr_opts = [
            "-gt", "65535", "-lco", "SPATIAL_INDEX=NO",
            "-nlt", "PROMOTE_TO_MULTI", "-ds_transaction",
            "-dsco", "SPATIALITE=YES", "-dim", "XY"
        ]

    @property
    def name(self):
        return self._name

    @property
    def tags(self):
        return self._tags

    @property
    def path(self):
        return self._path

    @path.setter
    def path(self, value):
        self._path = value

    @property
    def attributes(self):
        return [attr.db_name for attr in self._attributes]

    @property
    def attribute_table(self):
        return self._attribute_table

    @property
    def date(self):
        return self._date

    @property
    def pretile_key(self):
        layer_attributes = self._get_attribute_names(self._path)
        return "_".join(
            [os.path.splitext(os.path.basename(self._path))[0]]
            + ([self._layer] if self._layer else [])
            + [attr.name for attr in self._attributes]
            + (
                [
                    attr for attr in self._extended_attributes.columns
                    if attr.lower() in layer_attributes
                ] if self._extended_attributes is not None else []
            )
        )
    
    @property
    def pretile_path(self):
        return os.path.join(
            os.path.abspath("pretile"),
            self.pretile_key,
            "{}.db".format(self.pretile_key)
        )

    def _pretile(self, srs, bounds, **kwargs):
        working_dir = os.path.dirname(self.pretile_path)
        os.makedirs(working_dir, exist_ok=True)
        times, _ = self._do_initial_transform(working_dir, srs, bounds)
        
        return times

    def _do_initial_transform(self, working_dir, srs, bounds):
        times = []
        reproj_opts = self._base_ogr2ogr_opts + ["-t_srs", str(srs)]
        if self._layer:
            reproj_opts += [self._layer]

        # Do a first pass with just the reprojection and layer selection - sometimes trying to
        # include the spat/spat_srs extent filter in the same operation results in an incorrect
        # spatial extent in the output layer.
        initial_reproj_path = os.path.join(working_dir, self._make_name("_reproj.db"))
        with self._timed("Pretile - VectorTranslate #1 (reproject)", times):
            gdal.VectorTranslate(initial_reproj_path, self._path, format="SQLite", options=reproj_opts)

        if bounds:
            reproj_opts += ["-spat_srs", str(srs), "-spat"] \
                + [str(coord) for coord in bounds]

        if self._attributes:
            layer_attributes = self._get_attribute_names(initial_reproj_path)
            selected_attributes = [
                attr.name for attr in self._attributes if attr.name.lower() in layer_attributes
            ]
            
            if self._extended_attributes is not None:
                selected_attributes.extend([
                    attr for attr in self._extended_attributes.columns
                    if attr.lower() in layer_attributes
                ])
            
            reproj_opts += ["-select", ",".join(selected_attributes)]

        reproj_path = os.path.join(working_dir, "{}.db".format(self.pretile_key))
        with self._timed("Pretile - VectorTranslate #2 (crop/select)", times):
            ds = gdal.VectorTranslate(reproj_path, initial_reproj_path, format="SQLite", options=reproj_opts)
            ds.FlushCache()
            del ds

        return times, reproj_path

    def _rasterize(self, srs, min_pixel_size, block_extent, requested_pixel_size=None,
                   data_type=None, bounds=None, preserve_temp_files=False, **kwargs):
        times = []
        tmp_dir = "_".join((os.path.abspath(self._make_name()), str(uuid.uuid1())[:4]))
        if not os.path.exists(tmp_dir):
            os.makedirs(tmp_dir)

        if not preserve_temp_files:
            cleanup.register_temp_dir(tmp_dir)

        is_pretiled = os.path.exists(self.pretile_path)
        if is_pretiled:
            self.add_message((logging.INFO, "{} is pretiled.".format(self._name)))
            reproj_path = os.path.join(tmp_dir, "{}.db".format(self.pretile_key))
            if os.path.exists(self.pretile_path):
                # Ensure all accessory files are copied in case the WAL hasn't been written back.
                for pretile_file_path in glob("{}.*".format(os.path.splitext(self.pretile_path)[0])):
                    pretile_file_ext = os.path.splitext(pretile_file_path)[1]
                    dest_path = "{}{}".format(os.path.splitext(reproj_path)[0], pretile_file_ext)
                    shutil.copyfile(pretile_file_path, dest_path)
        else:
            pretile_times, reproj_path = self._do_initial_transform(tmp_dir, srs, bounds)
            times.extend(pretile_times)
        
        if not os.path.exists(reproj_path):
            self.add_message((logging.WARN, "No features remaining in the study area - resolution may be too coarse."))
            return None, None

        where_clause = "{} IS NOT NULL".format(self._id_attribute)
        if not self._raw:
            with self._timed("Tile - Build attribute table", times):
                has_data = self._build_attribute_table(reproj_path)
                if not has_data:
                    self.add_message((logging.WARN, "{} is empty - skipping".format(self._name)))
                    return None, None
        else:
            with self._timed("Tile - Build raw filter", times):
                if self._attributes[0].has_filter:
                    filtered_values = self._build_raw_filter(reproj_path)
                    if not filtered_values:
                        self.add_message((logging.WARN, "{} has no unfiltered values - skipping".format(self._name)))
                        return None, None
                    
                    where_clause += " AND CAST({} AS STR) IN ({})".format(
                        self._id_attribute,
                        ",".join(("'{}'".format(v) for v in filtered_values)))

        clip_path = os.path.join(tmp_dir, self._make_name("_clip.db"))
        with self._timed("Tile - VectorTranslate (filter)", times):
            gdal.VectorTranslate(clip_path, reproj_path, format="SQLite",
                                options=self._base_ogr2ogr_opts + [
                "-select", self._id_attribute,
                "-where", where_clause])

        # Check that some geometry actually made it through the filtering process - calling
        # gdal.Rasterize on an empty vector layer will cause a hard crash in GDAL.
        if VectorLayer.is_empty_layer(clip_path):
            self.add_message((logging.WARN, "{} is empty - skipping".format(self._name)))
            return None, None

        with self._timed("Tile - Data type/nodata value", times):
            self._data_type = data_type if data_type is not None \
                else self._data_type if self._data_type is not None \
                else self._get_native_data_type() if self._raw \
                else GDALHelper.best_fit_data_type(
                    (0, max(self._attribute_table) if self._attribute_table else 0))

            if self._nodata_value is None:
                self._nodata_value = GDALHelper.best_nodata_value(self._data_type)

        # Fix for complicated geometry making rasterization very slow (days instead
        # of hours).
        with self._timed("Tile - Clean multipolygons", times):
            self._clean_multipolygons(clip_path)

        tmp_raster_path = os.path.join(tmp_dir, self._make_name(".tiff"))
        with self._timed("Tile - Rasterize", times):
            gdal.Rasterize(tmp_raster_path, clip_path,
                layers=["exploded"],
                xRes=min_pixel_size, yRes=min_pixel_size,
                outputSRS=srs, outputBounds=bounds,
                attribute=self._id_attribute,
                noData=self._nodata_value,
                creationOptions=gdal_config.GDAL_RASTERIZE_CREATION_OPTIONS + ["SPARSE_OK=YES"],
                targetAlignedPixels=True,
                optim="VECTOR",
                allTouched=self._all_touched,
                options=gdal_config.GDAL_RASTERIZE_OPTIONS.copy() \
                    + ["-ot", GDALHelper.type_code_lookup.get(self._data_type) or "Float32"])

        return (
            times,
            RasterLayer(
                tmp_raster_path, self.attributes, self._attribute_table,
                date=self._date, tags=self._tags, allow_nulls=self._allow_nulls)
        )

    def is_empty(self):
        return VectorLayer.is_empty_layer(self._path, self._layer or 0)

    def _clean_multipolygons(self, path):
        ds = ogr.Open(path, 1)
        try:
            # Find the name of the table containing the geometry being rasterized.
            geometry_tables = ds.ExecuteSQL("SELECT f_table_name FROM geometry_columns LIMIT 1;")
            geometry_table = json.loads(geometry_tables[0].ExportToJson())["properties"]["f_table_name"]
            ds.ReleaseResultSet(geometry_tables)

            # Find the name of the feature that needs cleaning.
            features = ds.ExecuteSQL("PRAGMA table_info('{}')".format(geometry_table))
            geometry_feature = None
            for feature in features:
                feature_json = json.loads(feature.ExportToJson())
                feature_properties = feature_json.get("properties", {})
                if "POLYGON" in feature_properties.get("type", "").upper():
                    geometry_feature = feature_properties.get("name")
                    break

            ds.ReleaseResultSet(features)
            if not geometry_feature:
                self.add_message((logging.WARN, "Couldn't detect geometry feature name, skipped cleaning multipolygons."))
                return

            # Explode the multipolygon into multiple ordinary polygons to speed up GDAL processing.
            result = ds.ExecuteSQL(
                "SELECT ElementaryGeometries('{}', '{}', 'exploded', 'id_1', 'id_2');"
                .format(geometry_table, geometry_feature))

            ds.ReleaseResultSet(result)
        finally:
            ds = None

    def _make_name(self, ext=""):
        return "{}{}".format(self._name, ext)

    def _find_table_name(self, path):
        ValidationHelper.require_path(path)
        ds = ogr.Open(path, 1)
        if not ds:
            raise IOError("Error reading file: {}".format(path))

        try:
            base_filename = os.path.splitext(os.path.basename(self._path))[0].lower()
            all_tables = ds.ExecuteSQL("SELECT name FROM sqlite_master WHERE type = 'table';")
            matching_table = None
            for row in all_tables:
                table_name = row.GetField(0).lower()
                if table_name in base_filename or table_name in (self._layer.lower() if self._layer else ""):
                    matching_table = table_name
                    break
            
            ds.ReleaseResultSet(all_tables)
            return matching_table
        finally:
            ds = None

    def _build_raw_filter(self, path):
        ValidationHelper.require_path(path)
        ds = ogr.Open(path, 1)
        if not ds:
            raise IOError("Error reading file: {}".format(path))

        try:
            filtered_values = []
            table = self._find_table_name(path)
            unique_values = ds.ExecuteSQL("SELECT DISTINCT {} FROM {}".format(self._id_attribute, table))
            for row in unique_values:
                row_value = row.GetField(0)
                if self._attributes[0].filter(row_value):
                    filtered_values.append(row_value)
        
            ds.ReleaseResultSet(unique_values)
            
            return filtered_values
        except Exception as e:
            self.add_message((logging.ERROR, "Error in {}: {}".format(path, e)))
        finally:
            ds = None

    def _build_attribute_table(self, path):
        ValidationHelper.require_path(path)
        ds = ogr.Open(path, 1)
        if not ds:
            raise IOError("Error reading file: {}".format(path))

        layer = ds.GetLayer()
        if layer.GetFeatureCount() < 1:
            return False

        geom_table = layer.GetName()
        layer.CreateField(ogr.FieldDefn(self._id_attribute, ogr.OFTInteger))
        layer = None
        ds = None

        layer_conn = sqlite3.connect(path)
        layer_conn.text_factory = lambda s: fix_encoding(guess_bytes(s)[0])

        all_selected_attributes = [attr.name for attr in self._attributes]
        all_layer_attributes = pd.read_sql(
            f"PRAGMA TABLE_INFO({geom_table})", layer_conn
        ).name.to_list()

        # Select the attributes to be tiled and any needed to join to the extended
        # attribute table.
        selected_layer_attributes = set(
            a for a in all_selected_attributes if a.lower() in all_layer_attributes
        ).union(
            {c for c in self._extended_attributes.columns if c.lower() in all_layer_attributes}
            if self._extended_attributes is not None
            else set()
        )

        attr_select = ",".join((f'{a} AS "{a}"' for a in selected_layer_attributes))
        features = pd.read_sql(
            f"""
            SELECT
                _ROWID_ AS layer_rowid,
                {attr_select}
            FROM {geom_table}
            """,
            layer_conn
        )

        found_attributes = selected_layer_attributes.copy().union(
            set(self._extended_attributes.columns)
            if self._extended_attributes is not None
            else set()
        )

        missing_attributes = set(all_selected_attributes) - found_attributes
        if missing_attributes:
            self.add_message((logging.WARNING, "Attributes not found in {}: {}".format(
                path, ", ".join(missing_attributes))))

        try:
            unique_features = features.groupby(
                list(selected_layer_attributes), as_index=False
            ).agg(list)
            
            for attr in self._attributes:
                if attr.name.lower() not in all_layer_attributes:
                    continue
                
                def filter_sub(row):
                    row[attr.name] = (
                        attr.sub(row.get(attr.name))
                        if (attr.filter(row.get(attr.name)) if attr.has_filter else True)
                        else None
                    )

                    return row
                    
                unique_features = unique_features.apply(filter_sub, axis=1)
            
            if not self._allow_nulls:
                unique_features = unique_features[~unique_features.isna().any(axis=1)]

            unique_features[self._id_attribute] = np.arange(1, len(unique_features) + 1)

            if self._extended_attributes is not None and not self._extended_attributes.empty:
                feature_attribute_names = set(unique_features.columns) - {self._id_attribute}
                join_keys = list(
                    feature_attribute_names.intersection(
                        set(self._extended_attributes.columns)
                    )
                )

                join_dtypes = {c: str for c in join_keys}
                original_dtypes = unique_features.dtypes
                unique_features = pd.merge(
                    unique_features.astype(join_dtypes),
                    self._extended_attributes.astype(join_dtypes),
                    on=join_keys,
                    suffixes=["", "_extended"],
                    how="left",
                ).astype(original_dtypes)

            self._attribute_table = (
                unique_features[[self._id_attribute, *all_selected_attributes]]
                .set_index(self._id_attribute)
                .T
                .to_dict(orient="list")
            )

            unique_features.explode("layer_rowid")[
                [self._id_attribute, "layer_rowid"]
            ].to_sql("tiler_id", layer_conn)

            layer_conn.execute(
                f"""
                UPDATE {geom_table}
                SET {self._id_attribute} = t.{self._id_attribute}
                FROM tiler_id t
                WHERE {geom_table}._ROWID_ = t.layer_rowid
                """
            )
            
            layer_conn.commit()
            layer_conn.close()
            
            return True
        except Exception as e:
            self.add_message((logging.ERROR, "Error in {}: {}".format(path, e)))
            return False

    def _get_native_data_type(self):
        ds = ogr.Open(self._path, 0)
        if not ds:
            return None

        try:
            layer = ds.GetLayerByName(self._layer) if self._layer else ds.GetLayer(0)
            layer_def = layer.GetLayerDefn()
            field_idx = layer_def.GetFieldIndex(self._id_attribute)
            field = layer_def.GetFieldDefn(field_idx)
            field_type_name = field.GetTypeName().lower()

            # Kludge for fields of type "real", which are often floats, sometimes
            # getting a UInt type code in GetType().
            field_type_code = gdal.GDT_Float32 if field_type_name == "real" else field.GetType()

            field_type_code_family = gdal.GDT_Int32 if "int" in field_type_name else gdal.GDT_Float32
            return field_type_code or field_type_code_family
        except:
            return None
        finally:
            ds = None

    def _get_attribute_names(self, path):
        ds = ogr.Open(path)
        try:
            layer = ds.GetLayer()
            return [attr.name for attr in layer.schema]
        finally:
            ds = None

    @staticmethod
    def is_empty_layer(path, layer=0):
        if not path.startswith("PG:") and not os.path.exists(path):
            return True

        ds = ogr.Open(path, 0)
        if ds is None:
            return True

        try:
            layer = ds.GetLayer(layer)
            return layer.GetNextFeature() is None
        except:
            return True
        finally:
            ds = None
