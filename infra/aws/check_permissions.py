"""Run inside the app container on the server: what can its role do, and what can't it?

    infra/aws/ctl.sh run 'docker exec -i otherwise python - < /opt/otherwise/infra/aws/check_permissions.py'

Each line is one real call to AWS. A call that should be refused must be refused
with an access error; any other failure does not count as proof. Exits 1 on a miss.
"""
import os
import sys
import uuid

import boto3
from botocore.exceptions import ClientError

BUCKET = os.environ["APP_RUNS_S3_BUCKET"]
REFUSED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "AuthorizationError"}
s3, iam, ec2, logs, cw, ssm = (boto3.client(n) for n in ("s3", "iam", "ec2", "logs", "cloudwatch", "ssm"))
key = f"runs/permission-check/{uuid.uuid4().hex}.json"
bad = 0


def check(name, allowed, call):
    global bad
    try:
        call()
        got = "allowed"
    except ClientError as e:
        code = e.response["Error"]["Code"]
        got = "refused" if code in REFUSED else f"error {code}"
    ok = got == ("allowed" if allowed else "refused")
    bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {got:<10} {name}")


metric = [{"MetricName": "PermissionCheck", "Value": 1}]
print("role:", boto3.client("sts").get_caller_identity()["Arn"].split("/")[1])
check("write a result", True, lambda: s3.put_object(Bucket=BUCKET, Key=key, Body=b"{}", IfNoneMatch="*"))
check("read it back", True, lambda: s3.get_object(Bucket=BUCKET, Key=key))
check("list one run", True, lambda: s3.list_objects_v2(Bucket=BUCKET, Prefix="runs/permission-check/"))
check("delete a result", False, lambda: s3.delete_object(Bucket=BUCKET, Key=key))
check("write outside runs/", False, lambda: s3.put_object(Bucket=BUCKET, Key="elsewhere.json", Body=b"{}"))
check("list the whole bucket", False, lambda: s3.list_objects_v2(Bucket=BUCKET))
check("list all buckets", False, lambda: s3.list_buckets())
check("make the bucket public", False, lambda: s3.delete_public_access_block(Bucket=BUCKET))
check("list IAM users", False, lambda: iam.list_users())
check("list servers", False, lambda: ec2.describe_instances())
check("start a server", False, lambda: ec2.run_instances(ImageId="ami-00000000000000000", MinCount=1, MaxCount=1))
check("read logs", False, lambda: logs.describe_log_groups())
check("metric in another namespace", False, lambda: cw.put_metric_data(Namespace="SomethingElse", MetricData=metric))
check("read a stored parameter", False, lambda: ssm.get_parameter(Name="/anything"))
sys.exit(bool(bad))
