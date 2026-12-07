"""Build MediaConvert job settings with server-side encryption on every output group.

The encryption setting lives in each output group's destination settings:

    OutputGroupSettings.<Type>GroupSettings.DestinationSettings.S3Settings.Encryption
        EncryptionType       SERVER_SIDE_ENCRYPTION_S3 | SERVER_SIDE_ENCRYPTION_KMS
        KmsKeyArn            optional, only with SERVER_SIDE_ENCRYPTION_KMS
        KmsEncryptionContext optional, base64-encoded JSON string-to-string map
"""

from __future__ import annotations

import base64
import json

# Encryption modes supported by this sample.
MODE_S3 = "s3"  # SSE-S3, S3 managed key
MODE_KMS_AWS_MANAGED = "kms-aws-managed"  # SSE-KMS, AWS managed key aws/s3
MODE_KMS_CMK = "kms-cmk"  # SSE-KMS, customer managed key
MODES = (MODE_S3, MODE_KMS_AWS_MANAGED, MODE_KMS_CMK)


def build_encryption_settings(
    mode: str,
    kms_key_arn: str | None = None,
    encryption_context: dict[str, str] | None = None,
) -> dict:
    """Return the S3EncryptionSettings object for one output group."""
    if mode == MODE_S3:
        if kms_key_arn or encryption_context:
            raise ValueError("KMS key and encryption context only apply to SSE-KMS modes")
        return {"EncryptionType": "SERVER_SIDE_ENCRYPTION_S3"}

    if mode not in (MODE_KMS_AWS_MANAGED, MODE_KMS_CMK):
        raise ValueError(f"unknown mode {mode!r}, expected one of {MODES}")

    settings: dict = {"EncryptionType": "SERVER_SIDE_ENCRYPTION_KMS"}
    if mode == MODE_KMS_CMK:
        if not kms_key_arn:
            raise ValueError("mode kms-cmk requires a KMS key ARN")
        settings["KmsKeyArn"] = kms_key_arn
    elif kms_key_arn:
        raise ValueError("mode kms-aws-managed must not set a KMS key ARN")

    if encryption_context:
        raw = json.dumps(encryption_context, separators=(",", ":"), sort_keys=True)
        settings["KmsEncryptionContext"] = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return settings


def _destination_settings(encryption: dict) -> dict:
    return {"S3Settings": {"Encryption": encryption}}


def _h264_video() -> dict:
    return {
        "CodecSettings": {
            "Codec": "H_264",
            "H264Settings": {
                "RateControlMode": "QVBR",
                "QvbrSettings": {"QvbrQualityLevel": 7},
                "MaxBitrate": 5_000_000,
                "SceneChangeDetect": "TRANSITION_DETECTION",
            },
        }
    }


def _aac_audio() -> list[dict]:
    return [
        {
            "AudioSourceName": "Audio Selector 1",
            "CodecSettings": {
                "Codec": "AAC",
                "AacSettings": {
                    "Bitrate": 96_000,
                    "CodingMode": "CODING_MODE_2_0",
                    "SampleRate": 48_000,
                },
            },
        }
    ]


def build_job_settings(input_uri: str, output_prefix: str, encryption: dict) -> dict:
    """Job with one input and two output groups (MP4 file + HLS), both encrypted.

    output_prefix must be an s3:// URI ending with "/".
    """
    if not output_prefix.startswith("s3://") or not output_prefix.endswith("/"):
        raise ValueError("output_prefix must look like s3://bucket/prefix/")

    return {
        "TimecodeConfig": {"Source": "ZEROBASED"},
        "Inputs": [
            {
                "FileInput": input_uri,
                "TimecodeSource": "ZEROBASED",
                "VideoSelector": {},
                "AudioSelectors": {"Audio Selector 1": {"DefaultSelection": "DEFAULT"}},
            }
        ],
        "OutputGroups": [
            {
                "Name": "File Group",
                "OutputGroupSettings": {
                    "Type": "FILE_GROUP_SETTINGS",
                    "FileGroupSettings": {
                        "Destination": f"{output_prefix}mp4/",
                        "DestinationSettings": _destination_settings(encryption),
                    },
                },
                "Outputs": [
                    {
                        "NameModifier": "_h264",
                        "ContainerSettings": {"Container": "MP4", "Mp4Settings": {}},
                        "VideoDescription": _h264_video(),
                        "AudioDescriptions": _aac_audio(),
                    }
                ],
            },
            {
                "Name": "Apple HLS",
                "OutputGroupSettings": {
                    "Type": "HLS_GROUP_SETTINGS",
                    "HlsGroupSettings": {
                        "Destination": f"{output_prefix}hls/",
                        "DestinationSettings": _destination_settings(encryption),
                        "SegmentLength": 6,
                        "MinSegmentLength": 0,
                    },
                },
                "Outputs": [
                    {
                        "NameModifier": "_hls",
                        "ContainerSettings": {"Container": "M3U8", "M3u8Settings": {}},
                        "VideoDescription": _h264_video(),
                        "AudioDescriptions": _aac_audio(),
                    }
                ],
            },
        ],
    }
