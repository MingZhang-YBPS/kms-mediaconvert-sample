#!/usr/bin/env python3
"""Submit a MediaConvert job with server-side encrypted outputs and verify the result.

Examples:
    python src/mc_sse.py submit --input s3://<input-bucket>/sample.mp4 --mode kms-cmk --wait
    python src/mc_sse.py verify --job-id 1234567890123-abcdef
    python src/mc_sse.py submit --input s3://<input-bucket>/sample.mp4 --mode s3 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime

import boto3
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator

from job_settings import (
    MODE_KMS_CMK,
    MODE_S3,
    MODES,
    build_encryption_settings,
    build_job_settings,
)

DEFAULT_STACK = "mc-sse-sample"
TERMINAL_STATES = {"COMPLETE", "ERROR", "CANCELED"}


def stack_outputs(session: boto3.Session, stack_name: str) -> dict[str, str]:
    cfn = session.client("cloudformation")
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def parse_context(pairs: list[str] | None) -> dict[str, str] | None:
    if not pairs:
        return None
    ctx = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise SystemExit(f"--context expects key=value, got {pair!r}")
        ctx[key] = value
    return ctx


def split_s3_uri(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ValueError(f"not an s3:// URI: {uri}")
    bucket, _, key = uri[5:].partition("/")
    return bucket, key


# --------------------------------------------------------------------------- submit


def cmd_submit(args: argparse.Namespace, session: boto3.Session) -> int:
    role_arn, output_bucket, cmk_arn = args.role_arn, args.output_bucket, args.kms_key_arn
    if not (role_arn and output_bucket and (cmk_arn or args.mode != MODE_KMS_CMK)):
        outputs = stack_outputs(session, args.stack_name)
        role_arn = role_arn or outputs["MediaConvertRoleArn"]
        output_bucket = output_bucket or outputs["OutputBucketName"]
        cmk_arn = cmk_arn or outputs["KmsKeyArn"]

    key_arn = cmk_arn if args.mode == MODE_KMS_CMK else None
    encryption = build_encryption_settings(args.mode, key_arn, parse_context(args.context))

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output_prefix = f"s3://{output_bucket}/{args.mode}/{run_id}/"

    request = {
        "Role": role_arn,
        "Settings": build_job_settings(args.input, output_prefix, encryption),
        # Kept on the job so `verify --job-id` knows what to check.
        "UserMetadata": {
            "sse-mode": args.mode,
            "output-prefix": output_prefix,
            **({"kms-key-arn": key_arn} if key_arn else {}),
        },
        "Tags": {"project": args.stack_name},
    }

    if args.dry_run:
        shape = session.client("mediaconvert").meta.service_model.operation_model("CreateJob").input_shape
        report = ParamValidator().validate(request, shape)
        if report.has_errors():
            print(report.generate_report(), file=sys.stderr)
            return 1
        print(json.dumps(request, indent=2))
        return 0

    show_input_encryption(session, [args.input])

    mc = session.client("mediaconvert")  # regional endpoint; DescribeEndpoints is no longer required
    job = mc.create_job(**request)["Job"]
    job_id = job["Id"]
    print(f"\nSubmitted job {job_id}")
    print(f"  mode:          {args.mode}")
    print(f"  encryption:    {json.dumps(encryption)}")
    print(f"  output prefix: {output_prefix}")

    if not args.wait:
        print(f"\nCheck later with: python src/mc_sse.py verify --job-id {job_id}")
        return 0

    status = wait_for_job(mc, job_id)
    if status != "COMPLETE":
        return 1
    return verify(session, output_prefix, args.mode, key_arn)


def wait_for_job(mc, job_id: str, interval: int = 10) -> str:
    while True:
        job = mc.get_job(Id=job_id)["Job"]
        status = job["Status"]
        pct = job.get("JobPercentComplete")
        print(f"  status: {status}" + (f" ({pct}%)" if pct is not None else ""))
        if status in TERMINAL_STATES:
            if status == "ERROR":
                print(f"  error {job.get('ErrorCode')}: {job.get('ErrorMessage')}", file=sys.stderr)
            return status
        time.sleep(interval)


# --------------------------------------------------------------------------- verify


def cmd_verify(args: argparse.Namespace, session: boto3.Session) -> int:
    job = session.client("mediaconvert").get_job(Id=args.job_id)["Job"]
    meta = job.get("UserMetadata", {})
    if "sse-mode" not in meta:
        print("job was not created by this sample (no sse-mode user metadata)", file=sys.stderr)
        return 1
    print(f"Job {args.job_id}: status {job['Status']}\n")
    show_input_encryption(session, [i["FileInput"] for i in job["Settings"]["Inputs"]])
    if job["Status"] != "COMPLETE":
        return 1
    return verify(session, meta["output-prefix"], meta["sse-mode"], meta.get("kms-key-arn"))


def key_label(session: boto3.Session, key_arn: str) -> str:
    """Key ARN plus its alias, e.g. "arn:aws:kms:...:key/... (alias/mc-sse-sample)"."""
    try:
        aliases = session.client("kms").list_aliases(KeyId=key_arn)["Aliases"]
    except ClientError:
        return key_arn
    names = ", ".join(a["AliasName"] for a in aliases)
    return f"{key_arn} ({names})" if names else key_arn


def show_input_encryption(session: boto3.Session, input_uris: list[str]) -> None:
    """Print how each input object is encrypted at rest (informational).

    Inputs are protected by ordinary S3 server-side encryption (here: the input
    bucket's SSE-KMS default). The job needs no setting for this; S3 decrypts on
    read as long as the MediaConvert role has kms:Decrypt on the key.
    """
    s3 = session.client("s3")
    print("Input encryption (S3 server-side encryption, decrypted by S3 on read):")
    for uri in input_uris:
        bucket, key = split_s3_uri(uri)
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            print(f"  [WARN] {uri}  ->  cannot read metadata: {exc.response['Error'].get('Code')}")
            continue
        sse = head.get("ServerSideEncryption", "none")
        detail = sse
        if head.get("SSEKMSKeyId"):
            detail += f" {key_label(session, head['SSEKMSKeyId'])}"
        if head.get("BucketKeyEnabled"):
            detail += " [bucket key]"
        print(f"  {uri}  ->  {detail}")


def expected_encryption(session: boto3.Session, mode: str, cmk_arn: str | None) -> tuple[str, str | None]:
    """Return (ServerSideEncryption, SSEKMSKeyId) that every output object should have."""
    if mode == MODE_S3:
        return "AES256", None
    if mode == MODE_KMS_CMK:
        return "aws:kms", cmk_arn
    # MODE_KMS_AWS_MANAGED: S3 uses the AWS managed key aws/s3.
    aws_s3_key = session.client("kms").describe_key(KeyId="alias/aws/s3")["KeyMetadata"]["Arn"]
    return "aws:kms", aws_s3_key


def verify(session: boto3.Session, output_prefix: str, mode: str, cmk_arn: str | None) -> int:
    bucket, prefix = split_s3_uri(output_prefix)
    want_sse, want_key = expected_encryption(session, mode, cmk_arn)
    print(f"\nVerifying objects under {output_prefix}")
    print(f"  expected: ServerSideEncryption={want_sse}" + (f", SSEKMSKeyId={want_key}" if want_key else ""))

    s3 = session.client("s3")
    keys = [
        obj["Key"]
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        for obj in page.get("Contents", [])
    ]
    if not keys:
        print("  no objects found", file=sys.stderr)
        return 1

    failures = 0
    for key in keys:
        # HeadObject returns encryption metadata without needing kms:Decrypt.
        head = s3.head_object(Bucket=bucket, Key=key)
        sse = head.get("ServerSideEncryption")
        kms_key = head.get("SSEKMSKeyId")
        ok = sse == want_sse and (want_key is None or kms_key == want_key)
        failures += not ok
        detail = sse + (f" {kms_key}" if kms_key else "")
        print(f"  [{'OK' if ok else 'MISMATCH'}] {key}  ->  {detail}")

    print(f"\n{len(keys) - failures}/{len(keys)} objects encrypted as expected")
    return 1 if failures else 0


# --------------------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--region", help="AWS Region (defaults to your AWS config)")
    parser.add_argument("--profile", help="AWS named profile")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("submit", help="create a MediaConvert job with encrypted outputs")
    p.add_argument("--input", required=True, help="s3:// URI of the source video")
    p.add_argument("--mode", required=True, choices=MODES,
                   help="s3 = SSE-S3; kms-aws-managed = SSE-KMS with aws/s3; kms-cmk = SSE-KMS with the stack's key")
    p.add_argument("--stack-name", default=DEFAULT_STACK, help="CloudFormation stack to read defaults from")
    p.add_argument("--role-arn", help="override the MediaConvert role ARN")
    p.add_argument("--output-bucket", help="override the output bucket name")
    p.add_argument("--kms-key-arn", help="override the customer managed key ARN (kms-cmk mode)")
    p.add_argument("--context", action="append", metavar="KEY=VALUE",
                   help="KMS encryption context entry (SSE-KMS modes only, repeatable)")
    p.add_argument("--wait", action="store_true", help="wait for the job and verify output encryption")
    p.add_argument("--dry-run", action="store_true", help="validate and print the CreateJob request only")

    v = sub.add_parser("verify", help="check output object encryption of a finished job")
    v.add_argument("--job-id", required=True)

    args = parser.parse_args()
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    try:
        if args.command == "submit":
            return cmd_submit(args, session)
        return cmd_verify(args, session)
    except (ClientError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
