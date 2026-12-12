# ZCode 每日领套餐

自动领取 ZCode 的限时套餐，支持多账号和飞书推送。国内版（智谱 / bigmodel）和国际版（z.ai）账号都可以用。

基于 [L0NE-6/ZCode-Daily](https://github.com/L0NE-6/ZCode-Daily)（MIT），按「登录工具 + 单文件签到脚本 + GitHub Actions」的方式重新整理。

## 它做了什么

ZCode 没有传统意义上的「签到」，对应的是限时套餐领取：

1. 查询计费侧和运营活动位两个来源的套餐
2. 按优先级选出可领的套餐
3. 领取，并给运营活动位回执

领取前会补报两条客户端激活事件（启动、日活）。官方客户端会发送这两条事件，运营系统据此发放领取资格。

工作流每天北京时间 08:25 和 20:10 各运行一次。没有可领套餐、或本期已领取时，不推送。

## 第一次使用

### 1. 登录

```powershell
pip install requests
python zcode_login.py
```

脚本会打开登录页。登录你的账号并确认授权后，终端会输出一行内容，填到 Secret `ZCODE_TOKENS`。

> 登录动作在官方页面里完成。ZCode 没有可供脚本调用的短信登录接口，脚本只负责发起授权和接收结果。

国际版账号加 `--region intl`。多账号：每个账号分别运行一次，把输出的行用换行拼在一起。加 `--note 主号` 可以给账号加备注。

### 2. 配置 Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret：

| Secret | 必填 | 内容 |
| :--- | :--- | :--- |
| `ZCODE_TOKENS` | 是 | 登录工具输出的账号行，多账号每行一条 |
| `FEISHU_WEBHOOK` | 否 | 飞书自定义机器人的 Webhook 地址 |
| `ZCODE_CAPTCHA_PARAM` | 否 | 见下方「验证码」 |

### 3. 试运行

仓库 → Actions → ZCode Daily Checkin → Run workflow。想确认飞书能收到消息，勾选 `force_push`。

## 验证码

领取接口通常要求一个阿里云验证码参数（`X-Aliyun-Captcha-Verify-Param`）。**这个参数脚本无法自动生成**，这是 ZCode 侧的风控设计。

领取失败且报告里出现 `code=3007` 时，需要：

1. 打开 ZCode 客户端的领取页面，按 F12 打开开发者工具，切到 Network（网络）
2. 在页面里点一次领取，找到 `billing/claim` 这个请求
3. 复制请求头里 `X-Aliyun-Captcha-Verify-Param` 的值
4. 填到 Secret `ZCODE_CAPTCHA_PARAM`，或账号行的第 4 段

这个值通常只在当天有效，之后需要重新抓取。也就是说，**遇到验证码时 ZCode 的领取无法做到完全无人值守**。

## 账号行的格式

```
备注|jwt
```

即登录工具输出的内容。后面还可以选择性追加两段：

```
备注|jwt|device_mid|captcha_param
```

`device_mid` 不填时，脚本会为每个账号生成一个固定值。

## 已知限制

- **凭据过期后需要重新登录。** 脚本没有自动续期：签到报告出现「登录状态失效」时，重新运行 `zcode_login.py` 并更新 `ZCODE_TOKENS`。
- **验证码**见上一节。
- **套餐是否存在取决于官方活动。** 没有活动时脚本会报告「当前没有可领取的套餐」，这是正常情况。

## 本地运行

```powershell
python zcode_daily.py               # 预览并领取
python zcode_daily.py --preview     # 只查看有哪些套餐，不领取
python zcode_daily.py --only 2      # 只跑第 2 个账号
python zcode_daily.py --no-notify   # 不推送
```

## 验证情况

- 单元测试覆盖了两个套餐来源的合并、优先级选择、各类领取结果码的处理、活动时间窗口（15 项，全部通过）。
- 已确认套餐预览接口在未登录时返回「需要登录」，运营活动位接口可以正常访问。
- **还没有用真实账号完成过一次领取，也没有验证过验证码参数的实际格式。** 这些需要你本人登录后才能验证。

## 许可证

MIT。原始实现来自 [L0NE-6/ZCode-Daily](https://github.com/L0NE-6/ZCode-Daily)，版权归原作者所有。
