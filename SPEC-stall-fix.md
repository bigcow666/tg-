# tg- 卡死修复规格（2026-12-30）

## li 原始要求清单
- [x] 服务器现行就是 v2 版，不以“未更新旧版”解释卡死。
- [x] 单文件任务 Transfer 后 8 小时无 download-complete，队列不能再无限卡住。
- [x] 取消旧任务、清理缓存、发新任务后，新任务必须能被 worker 执行。
- [x] 下载卡死检测查清漏检路径并修复（无进度更新、字符串型 int64 字段、发送等待）。
- [x] 上传卡死检测与下载同口径：60 秒平均 <50KB/s 或 120 秒零进展 → 取消/重试，最多 3 次后失败。
- [x] Retryable 回队有上限，超限进 /failed，不无限循环。
- [x] 功能清单零丢失；媒体组形态、防误删、-n/-c、/range、个人号等既有功能不动。
- [x] 先红测（真实形状桩）后修复；本地验证，不拿服务器试；备好推送批次，推前等 li 方向。

## 假设（可证伪，排名）
1. updateFile 的 file id / downloaded_size 为字符串型 int64 时，回调查不到或抛错被吞，下载完成永不触发。若成立，字符串形状桩在旧代码变红、修复后绿。
2. 上传发送等待 7200 秒且无进度卡死检测，单 worker 被占满。若成立，无上传进展桩旧代码超时挂起、修复后按口径报错重试。
3. Retryable 无限回队把超时任务变成永久循环。若成立，连续 Retryable 桩旧代码永不进 failed。
4. 取消运行任务的 CancelledError 被误判 shutdown，worker 退出后无人拉起。若成立，取消后入队新任务旧代码不执行。
5. 下载进度重置/回退后旧样本不更新，误判或漏判。若成立，回退形状桩旧代码行为异常。

## 范围外
- 不改媒体组发送形态、防误删校验、限速口径、缓存策略。
- 不推 GitHub、不部署服务器（等 li 方向）。

## 结果（2026-12-30 本地，未推）
- 红测先行：字符串 file_id 旧代码红（downloadFile file_id='77' 透传），修复后绿。
- 双轴审查 Standards 7 项 / Spec 8 项发现已逐项修复并复测（字符串发送 ID、相册只删卡死条、防误删、worker 取消传播、新任务入队拉起 worker、120/60 口径、诊断单发不接卡死、send_text 120 秒上限）。
- 测试：test_stall_fix_stub 7/7、test_v2_stub 场景1-10、test_td_client_stub、test_image_extension_stub、test_td_login_stub 全过。桩测非真机，服务器验证待 li 方向后更新。
- 函数清单零丢失（只新增 _as_int/StallTracker/wait_messages_sent/ensure_queue_workers）。
- 推送批次备好：td_client.py、telegram_media_bot.py、test_stall_fix_stub.py、SPEC-stall-fix.md（tg.py 快速更新含前两文件）。未推。
