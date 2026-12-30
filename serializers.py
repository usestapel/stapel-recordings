"""Serializers for the stapel-recordings API."""
from drf_spectacular.extensions import OpenApiSerializerExtension
from rest_framework import serializers
from stapel_core.django.api.serializers import StapelDataclassSerializer

from .dto import (
    CreateRecordingResponse,
    JobDTO,
    MediaURLDTO,
    MultipartManifestDTO,
    MultipartMintDTO,
    MultipartStartDTO,
    RecordingDTO,
    SharedRecordingDTO,
    ShareUnlockDTO,
    TranscriptSegmentDTO,
    RecordingCapabilitiesDTO,
    UploadLimitsDTO,
    UploadLookupDTO,
    UploadSessionDTO,
)
from .schema_fields import ByteSizeField


class RecordingSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = RecordingDTO


class UploadSessionSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = UploadSessionDTO


class RecordingCapabilitiesSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = RecordingCapabilitiesDTO


class UploadLimitsSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = UploadLimitsDTO


class CreateRecordingResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = CreateRecordingResponse


class CreateRecordingRequestSerializer(serializers.Serializer):
    """Incoming payload to create a recording + open an upload session."""

    # Required under OWNERSHIP="workspace" (the default), refused under
    # OWNERSHIP="user" — see validate_workspace_id / validate.
    workspace_id = serializers.UUIDField(required=False, allow_null=True)
    title = serializers.CharField(max_length=500)
    source_type = serializers.CharField(max_length=32, required=False)
    language = serializers.CharField(max_length=10, required=False, allow_null=True)
    diarization_enabled = serializers.BooleanField(required=False, default=True)
    # The client's original filename. Its extension is validated against
    # UPLOAD_EXTENSION_ALLOWLIST and used to build the upload object key.
    filename = serializers.CharField(max_length=512)
    # Fingerprint v1 of the file (stapel_recordings.chunked), as the client
    # computed it: the same owner holding it already answers 409
    # recording_upload_duplicate before any row exists, unless
    # allow_duplicate.
    fingerprint = serializers.RegexField(r"^[0-9a-f]{64}$", required=False)
    allow_duplicate = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        from .conf import user_owned

        workspace_id = attrs.get("workspace_id")
        if user_owned():
            if workspace_id is not None:
                raise serializers.ValidationError(
                    {"workspace_id": [serializers.ErrorDetail(
                        "This deployment files recordings under their owner; "
                        "workspace_id is not accepted.", code="invalid")]}
                )
            attrs["workspace_id"] = None
        elif workspace_id is None:
            raise serializers.ValidationError(
                {"workspace_id": [serializers.ErrorDetail("This field is required.", code="required")]}
            )
        return attrs

    def validate_source_type(self, value):
        from .sources import is_valid_source_type, registered_source_types

        if value and not is_valid_source_type(value):
            raise serializers.ValidationError(  # noqa: R002
                f"unknown source_type {value!r}; registered: "
                f"{registered_source_types()}"
            )
        return value

    def validate_filename(self, value):
        from .services import UnsupportedUploadExtension, validated_upload_ext

        try:
            validated_upload_ext(value)
        except UnsupportedUploadExtension as exc:
            raise serializers.ValidationError(str(exc)) from exc  # noqa: R002
        return value


_SHA256_HEX = r"^[0-9a-f]{64}$"


class MultipartStartRequestSerializer(serializers.Serializer):
    file_size_bytes = ByteSizeField(min_value=1)
    content_type = serializers.CharField(max_length=255, required=False, allow_blank=True)
    # Names the object key's extension; defaults to the recording's upload
    # session key, else the declared content_type.
    filename = serializers.CharField(max_length=512, required=False)
    # Fingerprint v1 of the whole file (stapel_recordings.chunked). Present =
    # a verified upload: parts are minted later, bound to their hashes.
    fingerprint = serializers.RegexField(_SHA256_HEX, required=False)
    # The owner already holds this file (409 recording_upload_duplicate):
    # true processes it again, knowingly.
    allow_duplicate = serializers.BooleanField(required=False, default=False)


class MultipartStartResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MultipartStartDTO


class PartHashSerializer(serializers.Serializer):
    part_number = serializers.IntegerField(min_value=1)
    sha256 = serializers.RegexField(_SHA256_HEX)


class MultipartMintRequestSerializer(serializers.Serializer):
    parts = PartHashSerializer(many=True, allow_empty=False, max_length=100)


class MultipartMintResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MultipartMintDTO


class MultipartManifestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MultipartManifestDTO


class CompletedPartSerializer(serializers.Serializer):
    part_number = serializers.IntegerField(min_value=1)
    etag = serializers.CharField(max_length=256, allow_blank=True)
    sha256 = serializers.RegexField(_SHA256_HEX, required=False)


class MultipartCompleteRequestSerializer(serializers.Serializer):
    parts = CompletedPartSerializer(many=True)


class UploadLookupSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = UploadLookupDTO


class FinalizeUploadRequestSerializer(serializers.Serializer):
    file_size_bytes = ByteSizeField(required=False, min_value=0)


class TranscriptSegmentSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = TranscriptSegmentDTO


class TranscriptPageSerializer(serializers.Serializer):
    """The anchor-paginated envelope one transcript page arrives in.

    Written out rather than left to the paginator's generic schema so the
    generated client gets a *typed* page: without it ``items`` emits as an
    untyped list and every consumer re-declares the segment shape by hand,
    which is how the two ends drift.
    """

    items = TranscriptSegmentSerializer(many=True)
    # The anchor IS an integer: TranscriptPagination anchors on
    # `sequence_num` and the paginator copies the raw field value into the
    # envelope. Declaring `string` here made every generated client believe a
    # lie about every transcript longer than one page.
    next_anchor = serializers.IntegerField(allow_null=True)
    prev_anchor = serializers.IntegerField(allow_null=True)
    has_next = serializers.BooleanField()
    has_prev = serializers.BooleanField()
    count = serializers.IntegerField()


class RecordingPageSerializer(serializers.Serializer):
    """One page of the recordings list, newest first.

    Returned when the request carries ``anchor`` or ``limit``. The anchor is
    an opaque string (``<created_at>~<id>``): echo ``next_anchor`` back as
    ``anchor`` until ``has_next`` is false to walk the complete list.
    """

    items = RecordingSerializer(many=True)
    next_anchor = serializers.CharField(allow_null=True)
    prev_anchor = serializers.CharField(allow_null=True)
    has_next = serializers.BooleanField()
    has_prev = serializers.BooleanField()
    count = serializers.IntegerField()


class RecordingListResponseSerializer(serializers.Serializer):
    """Schema-only: ``GET /recordings`` answers EITHER the legacy array of
    recordings OR one :class:`RecordingPageSerializer` page, depending on
    whether the request carries ``anchor``/``limit``. Never instantiated at
    runtime; :class:`_RecordingListResponseSchema` maps it to that ``oneOf``.
    """


class _RecordingListResponseSchema(OpenApiSerializerExtension):
    target_class = RecordingListResponseSerializer

    def get_name(self, auto_schema=None, direction=None):
        return "RecordingListResponse"

    def map_serializer(self, auto_schema, direction):
        item = auto_schema.resolve_serializer(RecordingSerializer, direction).ref
        page = auto_schema.resolve_serializer(RecordingPageSerializer, direction).ref
        return {"oneOf": [{"type": "array", "items": item}, page]}


class SharedRecordingSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = SharedRecordingDTO


class JobSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = JobDTO


class MediaURLSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MediaURLDTO


class ShareUnlockRequestSerializer(serializers.Serializer):
    """Passcode presented to a share's unlock endpoint."""

    # Not required: a share without a passcode still answers here (with a
    # token), so a client can always unlock first and branch never.
    passcode = serializers.CharField(max_length=128, required=False, allow_blank=True)


class ShareUnlockResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ShareUnlockDTO

