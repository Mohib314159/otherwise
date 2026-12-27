# Otherwise on AWS

## What this is

This is a second, separate deployment of the app, on Amazon Web Services (AWS), next to the one on Render.
It addresses two problems: the free Render server is very small (512 MB of RAM and 0.1 CPU), and live-run results are lost when a server restarts without a persistent disk.
The Render deployment is unchanged: the S3 storage and metrics code is off unless its environment variables are set.

## The picture

```
 you (browser, one allowed address)        you (AWS CLI)
        |  HTTP, port 80                        |
        v                                       v
 +-- VPC --------------------------------+   Systems Manager
 |  security group                       |      |  shell on the server
 |     |                                 |      |
 |     v                                 |      |
 |  EC2 server <-------------------------+------+
 |   Docker container (the app)          |
 |     |               |                 |
 |  S3 gateway      internet gateway     |
 |  endpoint           |                 |
 +-----|---------------|-----------------+
       v               v
   S3 bucket      Planetary Computer (satellite data)

 container logs, job metrics, memory and disk  -->  CloudWatch
```

There are two CloudFormation templates. `infra/aws/storage.yaml` holds what must survive (the bucket and the log group). `infra/aws/app.yaml` holds what can be thrown away (network, permissions, server).

## The pieces, and why each one is there

### VPC and subnets
- **What it is:** a VPC is your own private network inside AWS, and a subnet is a slice of its addresses in one availability zone (a separate data centre area).
- **Here:** one VPC (`10.20.0.0/16`) with two subnets in two zones; the server can start in either.
- **Without it:** the server would have to sit in a network you did not define, and with one subnet it could only start in one zone.
- **Asked:** "Does two subnets make this highly available?" No. There is only one server; a second zone just gives the group somewhere else to start a replacement.

### Internet gateway and route table
- **What it is:** the internet gateway is the VPC's door to the internet, and the route table says which traffic goes where.
- **Here:** the default route (`0.0.0.0/0`) sends outbound traffic through the gateway, so the server can reach Planetary Computer, GitHub and AWS.
- **Without it:** the server could not build the app or fetch satellite data.
- **Asked:** "Why not a private subnet with a NAT gateway?" A NAT gateway would cost more than the server; here the security group blocks inbound traffic instead.

### Security group
- **What it is:** a firewall attached to the server, listing what may come in and go out.
- **Here:** nothing comes in unless you set `AllowedCidr`, which opens port 80 to one address; outbound is ports 443 and 80 only; port 22 (SSH) is never opened.
- **Without it:** you would have no control over who can reach the server.
- **Asked:** "How do you get a shell with port 22 closed?" Through Systems Manager: the agent on the server makes an outbound connection, so no inbound port is needed.

### EC2
- **What it is:** a rented virtual machine.
- **Here:** a `t3.small` by default, with a 16 GB encrypted disk, running Amazon Linux 2023 and one Docker container. A `t3` earns CPU credits for short bursts; it is set to `unlimited`, so it is not slowed when they run out, but sustained heavy use can be billed extra.
- **Without it:** there is nowhere to run the analysis.
- **Asked:** "Why EC2 and not a serverless service?" A live run is long, and job progress lives in one process's memory, so one ordinary server running the existing Docker image is the simplest fit.

### Auto Scaling group of one
- **What it is:** a rule that keeps a chosen number of servers running.
- **Here:** the number is 1 (on) or 0 (off), with a scheduled action that sets it to 0 at 12:00 UTC each day.
- **Without it:** a dead server would stay dead, and a forgotten one could run for days.
- **Asked:** "Why not allow two?" Jobs and progress are in one process's memory, so a second server would not know about the first one's jobs.

### Launch template and user data
- **What it is:** the launch template is the recipe for a new server, and user data is the script it runs on first boot.
- **Here:** the script installs Docker and the CloudWatch agent, fetches one exact git commit, builds the image and starts the container.
- **Without it:** every replacement server would have to be set up by hand.
- **Asked:** "Why a commit and not a branch?" So that rebuilding the server builds the same code.

### IAM role and instance profile
- **What it is:** a role is a set of permissions, and an instance profile is how a server is given that role.
- **Here:** the server may read and write objects under `runs/` in one bucket, list that prefix, write to one log group, publish metrics in the `Otherwise` namespace, and talk to Systems Manager. It has no S3 delete permission.
- **Without it:** you would have to put long-lived access keys on the server.
- **Asked:** "Is anything a wildcard?" Yes: the metric and Systems Manager statements use `Resource: "*"`. The metric one is limited by a namespace condition, and the Systems Manager one is the short list AWS publishes for a shell and nothing else.
- **Asked:** "What if someone takes over the app?" Code running in the container gets this role. It could add objects or log lines, but it could not delete or replace a stored result, read another bucket or touch any other service.

### IMDSv2 and the hop limit
- **What it is:** the instance metadata service is a local address where a server gets its temporary credentials; version 2 requires a session token first.
- **Here:** tokens are required, and the hop limit is 2 so that the app can ask from inside its container.
- **Without it:** with a hop limit of 1 the container could not get credentials; without required tokens, a simple forged request could be enough to read them.
- **Asked:** "What attack does IMDSv2 make harder?" Server-side request forgery, where an attacker tricks the app into fetching the metadata address.

### S3 bucket
- **What it is:** storage for files (objects), separate from any server.
- **Here:** holds finished runs under `runs/<id>/`; it is private, encrypted, refuses plain HTTP, keeps old versions for 30 days and is retained if the stack is deleted. Its own policy also refuses to replace a result JSON, whoever asks.
- **Without it:** results would vanish with the server's disk.
- **Asked:** "Why S3 and not the server's disk?" The disk is deleted with the server; the bucket is not.

### S3 gateway endpoint
- **What it is:** a route from the VPC straight to S3.
- **Here:** S3 traffic stays on Amazon's network.
- **Without it:** S3 traffic would go out through the internet gateway; it would still work.
- **Asked:** "Does it restrict who can use the bucket?" No. Access is controlled by IAM and the bucket's settings; no endpoint policy or bucket policy ties the bucket to this VPC.

### CloudWatch Logs
- **What it is:** a place that collects and searches log lines.
- **Here:** Docker sends the container's output to the log group `/otherwise-storage/app`, one stream per server plus one for its start-up script, kept for 14 days.
- **Without it:** logs would be lost with the server.
- **Asked:** "What happens if CloudWatch is slow?" Logging is non-blocking with a 4 MB buffer, so the app carries on, and lines can be dropped if the buffer fills.

### CloudWatch metrics and alarms
- **What it is:** a metric is a number recorded over time, and an alarm watches one against a threshold.
- **Here:** each finished job writes one JSON log line that CloudWatch turns into job time, peak memory, jobs done and failed, and storage failures; the agent reports memory and disk use; two alarms watch for a failed job and a failed save.
- **Without it:** you would only learn about problems by reading logs.
- **Asked:** "Who gets told when an alarm fires?" Nobody yet. The alarms have no actions, so you see their state in the console.

### Systems Manager
- **What it is:** an AWS service for managing servers, including opening a shell.
- **Here:** it is the only way to get a shell on the server.
- **Without it:** you would need SSH keys and an open port.
- **Asked:** "Why not the standard AWS managed policy?" It also allows reading every Parameter Store value, so the role lists only the actions needed.

### CloudFormation
- **What it is:** you describe resources in a file and AWS creates, updates or deletes them together (a stack).
- **Here:** two stacks, so the server can be deleted without touching the results.
- **Without it:** you would click everything by hand and could not reliably rebuild it.
- **Asked:** "How does it know the server actually worked?" The boot script sends a signal after the app answers its health check and has reached S3 from inside the container, and the stack waits up to 20 minutes for it.

## How a result survives losing the server

The server's disk is the working copy and S3 is the durable copy (`src/app/runstore.py`).

- **Publish order.** A run is several files. The app first checks whether the result is already stored. If not, the thumbnails and their metadata are uploaded first and the result JSON last, before the job is reported as done.
- **Commit marker.** S3 has no multi-file transaction, so the result JSON is what makes a run exist. No JSON means no run.
- **Restore on a miss.** If someone opens a run that is not on this disk, the app downloads it from S3, putting the JSON in place last, then serves it as usual. A "not found" answer is remembered for 30 seconds to avoid repeated requests.
- **503 or 404.** 404 means S3 answered and does not have the run. 503 means S3 could not be asked. After one failed read, the next ones get their 503 at once for 15 seconds, so an S3 outage cannot tie up the web server.
- **Submitting during an outage.** Also a 503. Starting a run without knowing whether it is already stored could show a second verdict under a link somebody has shared.
- **Half-written files.** A process can be killed while writing. A result JSON that does not parse is not stored, because it could never be replaced, and an image without its end marker is left out.
- **Retry and backfill.** A failed upload does not fail the run. It is retried every 60 seconds, and when the app starts it uploads any finished local runs that S3 lacks. Both need the server's disk to still exist.
- **Immutability.** A run that is already stored is left alone. The result JSON is also written only if no object of that name exists (`If-None-Match: *`), so two writers racing cannot replace it. That second guard covers the JSON only, not the thumbnails.

**Not covered.** These are lost with the server (or, for the first two, with the process):

- job progress and queue position (held in memory)
- a run that is still in progress
- batch ids (held in memory)
- analyst annotations (`review.sqlite` on the server's disk)
- the satellite-data cache
- a finished run whose upload had not yet succeeded

## Commands

Everything goes through `infra/aws/ctl.sh`, run from the repository root. It uses the CLI profile `otherwise` and the London region. Running the server uses credits.

```bash
infra/aws/ctl.sh deploy            # create or update everything, from the current commit (push it first)
infra/aws/ctl.sh status            # what is running, and the credits left
infra/aws/ctl.sh off               # remove the server; results stay in S3
infra/aws/ctl.sh on                # start a fresh one
infra/aws/ctl.sh allow 203.0.113.7 # let one address open the site (use your own; this one is an example)
infra/aws/ctl.sh deny              # close it again
infra/aws/ctl.sh run 'docker ps'   # run a command on the server through Systems Manager
infra/aws/ctl.sh delete-app        # delete the server, network and permissions; keep the results
```

`deploy` and `on` refuse to run unless the account is on the Free plan. `status` shows the server's address, which changes whenever the server is replaced. The site is HTTP, not HTTPS.

To use the site without opening the firewall at all, tunnel to it through Systems Manager (this needs AWS's Session Manager plugin), then open http://127.0.0.1:8800:

```bash
aws --profile otherwise ssm start-session --target SERVER_ID \
  --document-name AWS-StartPortForwardingSession --parameters portNumber=80,localPortNumber=8800
```

Read the logs:

```bash
aws --profile otherwise logs tail /otherwise-storage/app --since 1h --follow
```

What deleting leaves behind: `delete-app` keeps the storage stack. Deleting `otherwise-storage` as well removes the log group but deliberately keeps the bucket.

## Look at it in the console

Sign in to the AWS Management Console and pick the London region (eu-west-2).

- **EC2:** EC2 > Instances > the one named `otherwise-app`. Notice the instance type, the IAM role and that IMDSv2 is required.
- **VPC security group:** VPC > Security groups > the Otherwise server group. Notice at most one inbound rule (port 80, one address), no port 22, and two outbound rules.
- **S3:** S3 > the bucket from the storage stack's outputs > `runs/`. Notice one folder per run, "Block all public access" on, encryption and versioning.
- **IAM role:** IAM > Roles > the `RoleName` output. Read the three inline policies and notice there is no delete action on S3.
- **CloudWatch Logs:** CloudWatch > Log groups > `/otherwise-storage/app`. Notice one stream per server, one more ending in `-boot` for its start-up script, and the `job_finished` lines.
- **CloudWatch metrics:** CloudWatch > All metrics > Otherwise. Notice the job metrics under `Service`, and memory and disk use. Under Alarms, look at the two alarm states.

## Cost

| Billed | Resources |
|---|---|
| By the hour while it exists | server, disk, public IPv4 address |
| By use | S3, logs, metrics (and the alarms on them) |
| Free | VPC, security group, IAM, gateway endpoint, Auto Scaling, CloudFormation |

List prices in eu-west-2 on 2026-12-27, before tax: `t3.small` $0.0236 an hour, public IPv4 address $0.005 an hour, disk $0.0928 per GB-month (about $0.002 an hour for 16 GB). That is **about $0.03 an hour while the server is on**. If both CPUs run flat out for long enough to use up the free credits, the surplus is $0.05 per vCPU-hour, so the ceiling is about $0.13 an hour. S3, logs and metrics are billed by use on top; at one or two runs a day the stored data is a few megabytes.

The off switch (`ctl.sh off`, `Servers=0`, or the 12:00 UTC schedule) removes the server, its disk and its address. S3 objects and logs stay. The schedule runs once a day, so switch off by hand when you finish.

## Results

### (a) Analysis on AWS and on Render

`scripts/bench_deployment.py` runs one case against a deployment and compares two result files. It drops timestamps, timings, the label and the imagery fields, then compares everything else exactly.

```bash
python -m scripts.bench_deployment run --base "http://$ADDRESS" --name ec2 --case richmond
python -m scripts.bench_deployment run --base https://otherwise-r1vd.onrender.com --name render --case richmond
python -m scripts.bench_deployment compare docs/bench/aws/render-richmond.json docs/bench/aws/ec2-richmond.json
```

Both runs of a pair start together, on servers with the same settings and the same code for reading satellite data, with no stored result and an empty satellite cache. Times are from submitting to "done", checked every 5 seconds. Raw numbers: `docs/bench/aws-2026-12-27.json`. Richmond on Render excludes 16 s spent queuing behind Austin. One run per area on each server, so these are single measurements, not averages of repeats.

| Area | Render (0.1 CPU, 512 MB) | AWS `t3.small` (2 vCPU, 2 GB) | Speed-up | Verdict |
|---|---|---|---|---|
| Grünheide | 15 min 38 s | 3 min 10 s | 4.9x | REAL on both |
| Austin | 10 min 42 s | 2 min 55 s | 3.7x | REAL on both |
| Richmond | 13 min 34 s | 2 min 55 s | 4.6x | CANT_TELL on both |
| **Mean** | **13 min 18 s** | **3 min 00 s** | **4.4x** | |

**Are the results the same?** Same verdict and the same reasons. A few numbers differ (11 for Grünheide, 10 for Austin, 7 for Richmond), all in about the 14th significant digit (largest relative difference 9e-14), which is ordinary rounding between different processors. Everything else is equal exactly, apart from times and dates. Two overlapping halves of one radar pass are averaged, and the audit log names whichever downloaded first as the original; the comparison treats such a pair as the same pair.

**Peak memory of the job on AWS:** 394 MB for Grünheide, 353 MB for Austin and 418 MB for Richmond, from the `JobPeakMemoryMB` metric. Render's cannot be read from outside.

**Same API.** 30 pages and routes that do not start a job were requested from both on 2026-12-27. 21 were byte-identical and the other 9 differ as expected: `/api/health` adds the S3 status, and the eight `/v/<id>` share pages contain the site's own address.

**Before the data API fix.** The first attempt at Grünheide used the old code, when every control-area read was falling back to a slow local decode (see `DECISIONS.md`, 2026-12-27). Render stopped at its 40-minute limit, 56 of 225 images into the "sentinel-2 controls" stage. AWS finished that stage 1,131 s after submitting; the run was stopped by hand at about 25 minutes, in the last stage, to install the fix. That improvement came from the fix, not from AWS, so it is not part of the speed-up above.

### (b) Recovery tests

| Test | Outcome |
|---|---|
| Delete every local file of a finished live run, then request it | Passed: the result, its frame list and both images came back identical, byte for byte |
| Replace the whole server (new machine, empty disk), then request it | Passed: the new server had no results folder at all, and served the same bytes in under 2 seconds |
| Kill the app in the middle of a run | The unfinished run is lost: its job answers 404 and nothing resumes it. See "SQS" in `DECISIONS.md` |
| Upload fails, then succeeds on retry | Unit tests only (`tests/test_app_runstore.py`); not forced on AWS |

`infra/aws/check_recovery.py` records a hash of everything the site serves for a run and compares it later.

### (c) Permission tests

`infra/aws/check_permissions.py` makes one real call per line, inside the container:

```bash
infra/aws/ctl.sh run 'docker exec -i otherwise python - < /opt/otherwise/infra/aws/check_permissions.py'
```

It leaves one small object under `runs/permission-check/`, because the role cannot delete.

| Test, using the server's role | Outcome |
|---|---|
| Write, read and list one run under `runs/` | Allowed |
| Create a result; replace that same result | Allowed; refused |
| Delete an object | Refused |
| Write outside `runs/`, list the whole bucket | Refused |
| List all buckets, make the bucket public | Refused |
| List IAM users, list servers, start a server | Refused |
| Read logs, read a stored parameter | Refused |
| Publish a metric in another namespace | Refused |

All 16 checks gave the expected answer on 2026-12-27. Without credentials, the bucket answers 403.

### (d) Network tests

`infra/aws/check_network.sh` makes the server connect to its own public address, so the traffic arrives through the security group like anyone else's. "Blocked" only means something beside a control, so it also checks that the same ports answer on the inside, and that port 80 does open when it is allowed.

| Port | Listening on the server | Firewall closed | One address allowed |
|---|---|---|---|
| 22 (SSH) | yes | blocked | blocked |
| 80 (the site) | yes | blocked | open |
| 443, 7860, 8080 | not tested | blocked | blocked |

The server was managed throughout through Systems Manager with no inbound rule. Not tested: a request from a second address while the first is allowed.

## Known limits

- **The Free plan ends.** The AWS project closes when the plan expires or its credits run out, and the bucket goes with it unless the plan is upgraded or the results are copied out first. "Persistent" here means it survives losing the server, not losing the AWS project.
- One server only. While it is off or being replaced, the site is down.
- The group checks the EC2 server's health, not the app's. Docker restarts a container that exits, but an app that hangs is not replaced.
- HTTP only, open to at most one address. This is not a public site.
- Alarms notify nobody.
- `APP_REVIEW_TOKEN` is not set here, so analyst annotations cannot be added on this deployment.
- Everything listed under "Not covered" above.
