#!/usr/bin/env bash
# Everything done to the AWS deployment goes through here.
#   infra/aws/ctl.sh deploy [commit]     create or update both stacks (default: current commit, which must be pushed)
#   infra/aws/ctl.sh on | off            start a fresh server | remove it (results stay in S3)
#   infra/aws/ctl.sh allow <ip> | deny   let one address open the site over HTTP | close it again
#   infra/aws/ctl.sh status              what is running
#   infra/aws/ctl.sh run '<command>'     run a shell command on the server through Systems Manager
#   infra/aws/ctl.sh delete-app          delete everything except results and the bucket
set -euo pipefail
cd "$(dirname "$0")/../.."
PROFILE=${AWS_PROFILE_NAME:-otherwise} REGION=${AWS_REGION_NAME:-eu-west-2}
DATA=otherwise-storage APP=otherwise-app
# environment keys would silently win over the profile in some tools
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
export AWS_PAGER=""
a() { aws --profile "$PROFILE" --region "$REGION" "$@"; }
out() { a cloudformation describe-stacks --stack-name "$1" --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" --output text; }
# from the resource, not the stack output: outputs only exist once an operation has finished
group() { a cloudformation describe-stack-resource --stack-name $APP --logical-resource-id Servers1 \
  --query StackResourceDetail.PhysicalResourceId --output text; }
# by tag, not by stack output: outputs only exist once the stack has finished, and a
# server that is still building is the one you most want to look at
server() { a ec2 describe-instances --filters Name=tag:app,Values=otherwise Name=instance-state-name,Values=running \
  --query 'sort_by(Reservations[].Instances[], &LaunchTime)[-1].InstanceId' --output text; }
# update one parameter, keep the rest
set_param() {
  local keep=() k
  for k in $(a cloudformation describe-stacks --stack-name $APP --query 'Stacks[0].Parameters[].ParameterKey' --output text); do
    [ "$k" = "$1" ] || keep+=("ParameterKey=$k,UsePreviousValue=true")
  done
  a cloudformation update-stack --stack-name $APP --use-previous-template --capabilities CAPABILITY_IAM \
    --parameters "ParameterKey=$1,ParameterValue=$2" "${keep[@]}" --query StackId --output text
  a cloudformation wait stack-update-complete --stack-name $APP
}
need_free_plan() {
  local plan; plan=$(aws --profile "$PROFILE" --region us-east-1 freetier get-account-plan-state --query accountPlanType --output text)
  [ "$plan" = FREE ] || { echo "account plan is $plan, not FREE: stopping" >&2; exit 1; }
}

# a function, so bash reads the whole file first and editing it mid-run is harmless
main() {
case "${1:-}" in
  deploy)
    need_free_plan
    commit=$(git rev-parse "${2:-HEAD}")
    [ -n "$(git branch -r --contains "$commit")" ] || { echo "$commit is not pushed; the server could not fetch it" >&2; exit 1; }
    a cloudformation deploy --stack-name $DATA --template-file infra/aws/storage.yaml --no-fail-on-empty-changeset
    a cloudformation deploy --stack-name $APP --template-file infra/aws/app.yaml --capabilities CAPABILITY_IAM \
      --no-fail-on-empty-changeset --parameter-overrides "AppCommit=$commit" Servers=1 \
      "BucketName=$(out $DATA BucketName)" "LogGroupName=$(out $DATA LogGroupName)" ${INSTANCE_TYPE:+InstanceType=$INSTANCE_TYPE} \
      "AmiId=$(a ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 --query Parameter.Value --output text)"
    # if it had been switched off, the stack leaves it off
    a autoscaling set-desired-capacity --auto-scaling-group-name "$(group)" --desired-capacity 1
    ;;
  on)  need_free_plan
       a autoscaling set-desired-capacity --auto-scaling-group-name "$(group)" --desired-capacity 1
       echo "starting; the image is built on the server, so allow several minutes" ;;
  off) a autoscaling set-desired-capacity --auto-scaling-group-name "$(group)" --desired-capacity 0 ;;
  allow) [[ "${2:-}" =~ ^[0-9]+(\.[0-9]+){3}$ ]] || { echo "usage: allow <ipv4 address>" >&2; exit 1; }
         set_param AllowedCidr "$2/32" ;;
  deny)  set_param AllowedCidr "" ;;
  status)
    aws --profile "$PROFILE" --region us-east-1 freetier get-account-plan-state \
      --query '{plan:accountPlanType,credits:accountPlanRemainingCredits.amount}' --output table
    a ec2 describe-instances --filters Name=tag:app,Values=otherwise Name=instance-state-name,Values=pending,running,stopping,stopped \
      --query 'Reservations[].Instances[].{id:InstanceId,type:InstanceType,state:State.Name,ip:PublicIpAddress,since:LaunchTime}' --output table ;;
  run)
    id=$(server); [ "$id" != None ] || { echo "no server is running" >&2; exit 1; }
    params=$(python3 -c 'import json,sys; print(json.dumps({"commands":[sys.argv[1]],"executionTimeout":["3600"]}))' "$2")
    cmd=$(a ssm send-command --instance-ids "$id" --document-name AWS-RunShellScript --parameters "$params" --query Command.CommandId --output text)
    while :; do
      sleep 2
      st=$(a ssm get-command-invocation --command-id "$cmd" --instance-id "$id" --query Status --output text 2>/dev/null || echo Pending)
      case $st in Pending|InProgress|Delayed) ;; *) break ;; esac
    done
    a ssm get-command-invocation --command-id "$cmd" --instance-id "$id" --query StandardOutputContent --output text
    a ssm get-command-invocation --command-id "$cmd" --instance-id "$id" --query StandardErrorContent --output text >&2
    [ "$st" = Success ] ;;
  delete-app)
    a cloudformation delete-stack --stack-name $APP
    a cloudformation wait stack-delete-complete --stack-name $APP
    echo "server and network deleted; results are still in $(out $DATA BucketName)" ;;
  *) sed -n '2,8p' "$0"; exit 1 ;;
esac
}
main "$@"; exit
