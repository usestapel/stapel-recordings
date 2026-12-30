"""Serializer fields that exist for what they declare in the OpenAPI schema."""
from drf_spectacular.extensions import OpenApiSerializerFieldExtension
from rest_framework import serializers


class ByteSizeField(serializers.IntegerField):
    """An ``IntegerField`` carrying a byte size, declared ``format: int64``.

    Validation and rendering are ``IntegerField``'s own. Without the format a
    typed client generates a 32-bit number, and the default upload ceilings do
    not fit in one.
    """


class ByteSizeFieldExtension(OpenApiSerializerFieldExtension):
    target_class = ByteSizeField

    def map_serializer_field(self, auto_schema, direction):
        # On top of the integer mapping rather than ``extend_schema_field``,
        # which replaces the schema and would drop ``minimum``.
        schema = auto_schema._map_serializer_field(
            self.target, direction, bypass_extensions=True
        )
        return {**schema, "format": "int64"}
