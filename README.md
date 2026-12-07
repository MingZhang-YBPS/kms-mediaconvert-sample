# MediaConvert 服务端加密（SSE）示例

对应文档：[Implementing server-side encryption](https://docs.aws.amazon.com/mediaconvert/latest/ug/implementing-server-side-encryption.html)

这个项目用 CloudFormation 建好所需资源，再用一个 Python 脚本提交 MediaConvert 作业，让输出文件在上传到 S3 时按指定方式加密，最后逐个检查输出对象的加密属性。

## 文档要点与项目实现的对应

| 文档要求 | 项目中的位置 |
| --- | --- |
| 输入文件按普通 S3 对象的方式做服务端加密 | `template.yaml` 中 `InputBucket` 默认加密为 SSE-KMS（客户托管密钥） |
| 输出默认不加密，需在作业的每个输出组里设置 `S3EncryptionSettings` | `src/job_settings.py`，MP4 文件组和 HLS 组都设置了 `DestinationSettings.S3Settings.Encryption` |
| `S3ServerSideEncryptionType` 选 Amazon S3 或 AWS KMS | `--mode s3` → `SERVER_SIDE_ENCRYPTION_S3`；`--mode kms-*` → `SERVER_SIDE_ENCRYPTION_KMS` |
| 选 KMS 时可选填客户托管密钥 ARN，不填则用 `aws/s3` | `--mode kms-cmk` 填 `KmsKeyArn`；`--mode kms-aws-managed` 不填 |
| 给 MediaConvert 角色授予 `kms:Encrypt`、`kms:GenerateDataKey`，复用输出作输入时还要 `kms:Decrypt` | `template.yaml` 中 `MediaConvertRole` 的 `kms-access` 策略 |
| 读取输出的用户/角色需要 `kms:Decrypt` | 见下文“访问加密后的输出” |

## 目录结构

```
template.yaml        KMS 密钥、输入/输出桶、MediaConvert 服务角色
src/job_settings.py  生成作业设置（含 S3EncryptionSettings）
src/mc_sse.py        提交作业、等待完成、校验输出加密（submit / verify）
requirements.txt
```

## 三种加密模式

| `--mode` | EncryptionType | KmsKeyArn | 输出对象的预期结果 |
| --- | --- | --- | --- |
| `s3` | `SERVER_SIDE_ENCRYPTION_S3` | 不设置 | `ServerSideEncryption=AES256` |
| `kms-aws-managed` | `SERVER_SIDE_ENCRYPTION_KMS` | 不设置 | `aws:kms`，密钥为 `alias/aws/s3` |
| `kms-cmk` | `SERVER_SIDE_ENCRYPTION_KMS` | 本栈创建的密钥 | `aws:kms`，密钥为本栈的 KMS 密钥 |

SSE-KMS 模式下还可以用 `--context key=value`（可重复）设置 `KmsEncryptionContext`，脚本会把它转成 base64 编码的 JSON。

## 前提

- AWS CLI v2，凭证有权限创建 CloudFormation 栈、IAM 角色、KMS 密钥和 S3 桶
- Python 3.11+
- 一个测试用视频文件（任意带音轨的 MP4 即可）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

## 1. 部署资源

```bash
aws cloudformation deploy \
  --stack-name mc-sse-sample \
  --template-file template.yaml \
  --capabilities CAPABILITY_NAMED_IAM

aws cloudformation describe-stacks --stack-name mc-sse-sample \
  --query 'Stacks[0].Outputs' --output table
```

## 2. 上传输入文件

输入桶默认加密是 SSE-KMS，直接上传即可，S3 会自动用本栈的密钥加密：

```bash
INPUT_BUCKET=$(aws cloudformation describe-stacks --stack-name mc-sse-sample \
  --query "Stacks[0].Outputs[?OutputKey=='InputBucketName'].OutputValue" --output text)

aws s3 cp ./sample.mp4 "s3://$INPUT_BUCKET/sample.mp4"
aws s3api head-object --bucket "$INPUT_BUCKET" --key sample.mp4 \
  --query '{SSE:ServerSideEncryption,Key:SSEKMSKeyId}'
```

## 3. 提交作业并校验

先看一下将要发送的 CreateJob 请求（本地校验参数，不创建作业）：

```bash
python src/mc_sse.py submit --input "s3://$INPUT_BUCKET/sample.mp4" --mode kms-cmk --dry-run
```

分别运行三种模式，`--wait` 会等待作业完成并检查所有输出对象：

```bash
python src/mc_sse.py submit --input "s3://$INPUT_BUCKET/sample.mp4" --mode s3 --wait
python src/mc_sse.py submit --input "s3://$INPUT_BUCKET/sample.mp4" --mode kms-aws-managed --wait
python src/mc_sse.py submit --input "s3://$INPUT_BUCKET/sample.mp4" --mode kms-cmk --wait --context purpose=demo
```

不加 `--wait` 时，之后可以单独校验：

```bash
python src/mc_sse.py verify --job-id <job-id>
```

`kms-cmk` 模式的输出大致如下。先打印输入对象的加密方式（来自输入桶的默认加密，作业里不需要设置），再逐个检查输出：

```
Input encryption (S3 server-side encryption, decrypted by S3 on read):
  s3://mc-sse-sample-input-.../sample.mp4  ->  aws:kms arn:aws:kms:...:key/... (alias/mc-sse-sample) [bucket key]

Submitted job 1796614977445-lvrais
  mode:          kms-cmk
  ...

Verifying objects under s3://mc-sse-sample-output-.../kms-cmk/20250101T000000Z/
  expected: ServerSideEncryption=aws:kms, SSEKMSKeyId=arn:aws:kms:...:key/...
  [OK] kms-cmk/20250101T000000Z/hls/sample.m3u8  ->  aws:kms arn:aws:kms:...:key/...
  [OK] kms-cmk/20250101T000000Z/hls/sample_hls.m3u8  ->  aws:kms arn:aws:kms:...:key/...
  [OK] kms-cmk/20250101T000000Z/hls/sample_hls_00001.ts  ->  aws:kms arn:aws:kms:...:key/...
  [OK] kms-cmk/20250101T000000Z/mp4/sample_h264.mp4  ->  aws:kms arn:aws:kms:...:key/...
```

## 访问加密后的输出

SSE-KMS 加密的对象，下载者除了 `s3:GetObject` 外还需要对应密钥的 `kms:Decrypt`，否则会返回 `AccessDenied`。

- `kms-aws-managed`：`aws/s3` 的密钥策略已允许本账号内的主体通过 S3 使用，有 `s3:GetObject` 即可下载；这种密钥无法跨账号共享。
- `kms-cmk`：本栈的密钥策略把授权交给 IAM，需要在用户/角色的 IAM 策略中加入：

```json
{
  "Effect": "Allow",
  "Action": "kms:Decrypt",
  "Resource": "<KmsKeyArn>",
  "Condition": { "StringEquals": { "kms:ViaService": "s3.<region>.amazonaws.com" } }
}
```

## 注意事项

- **加密设置按输出组生效**。作业里有几个输出组，就要在每个组的 `DestinationSettings` 里各设置一次，漏设的组会按输出桶的默认加密处理。
- **`kms:Decrypt` 的用途**。文档只要求写输出时有 `kms:Encrypt` 和 `kms:GenerateDataKey`。本示例的角色还授予了 `kms:Decrypt`，原因有三：输入桶是 SSE-KMS；S3 对 SSE-KMS 对象做分段上传时需要 `kms:Decrypt`，大文件输出会用到；输出还可能作为下一个作业的输入。
- **`aws/s3` 不需要 IAM 授权**。它的密钥策略已按 `kms:CallerAccount` 和 `kms:ViaService` 放行本账号，所以 `kms-aws-managed` 模式不需要给角色额外加 KMS 权限。
- **输出桶默认是 SSE-S3**。自 2023 年 1 月起 S3 新对象默认都会用 SSE-S3 加密，所以 `s3` 模式的结果和不设置时一样；它的作用是在作业层面明确声明加密要求。本示例刻意不给输出桶配置 SSE-KMS 默认加密，这样看到的 KMS 加密结果完全来自作业设置。
- **密钥与桶须在同一 Region**。SSE-KMS 使用的密钥必须和目标桶在同一个 Region。
- **加密上下文**。设置 `KmsEncryptionContext` 后，可以在 KMS 密钥策略或 IAM 策略里用 `kms:EncryptionContext:<key>` 做条件限制，CloudTrail 中也能看到这些键值。
- **MediaConvert 端点**。脚本直接使用区域端点，不再调用 `DescribeEndpoints`（AWS 已不再要求）。

## 清理

```bash
OUTPUT_BUCKET=$(aws cloudformation describe-stacks --stack-name mc-sse-sample \
  --query "Stacks[0].Outputs[?OutputKey=='OutputBucketName'].OutputValue" --output text)

aws s3 rm "s3://$INPUT_BUCKET" --recursive
aws s3 rm "s3://$OUTPUT_BUCKET" --recursive
aws cloudformation delete-stack --stack-name mc-sse-sample
```

删除栈后，KMS 密钥会进入 7 天的待删除期，期间可以撤销删除。
