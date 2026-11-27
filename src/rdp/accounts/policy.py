"""账号领域的具名边界（06 G1-G3），不读配置、时钟、数据库或生成秘密。"""

from datetime import timedelta

from rdp.infra.actors import DISPLAY_NAME_MAX_CHARS as DISPLAY_NAME_MAX_CHARS

# 登录名是稳定的机器标识；不折叠大小写、不修剪空白，避免两个输入暗中指向同一账号。
LOGIN_NAME_PATTERN = r"^[a-z][a-z0-9_.-]{2,31}$"
LOGIN_NAME_MIN_CHARS = 3
LOGIN_NAME_MAX_CHARS = 32
# 内部平台放宽为最少 4 个字符，不再强制 10 位以上复杂长密码。
PASSWORD_MIN_CHARS = 4
PASSWORD_MAX_CHARS = 128
# 长度诊断由同一边界生成；HTTP 校验与领域校验共用，不回显密码原文。
PASSWORD_TOO_SHORT_MESSAGE = f"密码至少需要 {PASSWORD_MIN_CHARS} 个字符"
PASSWORD_TOO_LONG_MESSAGE = f"密码最多 {PASSWORD_MAX_CHARS} 个字符"
# 内部工作站放宽会话空闲有效期至 365 天，避免 7 天频繁踢出重登。
SESSION_IDLE_TIMEOUT = timedelta(days=365)
# 每次请求都验证会话；正常持久化最多提前不足 60 秒过期，BUSY 跳过刷新时仍按旧活动时刻到期。
SESSION_TOUCH_INTERVAL = timedelta(seconds=60)
# 活动刷新是尽力而为的附属写入，独立连接的 BEGIN IMMEDIATE 最多等 100 毫秒，不拖住正常读取。
SESSION_TOUCH_LOCK_TIMEOUT_MS = 100
# 256 位随机令牌，不是人选密码；SHA-256 可抗穷举且不需 Argon2 的资源成本。
SESSION_TOKEN_BYTES = 32
# 这里只声明令牌格式，不含任何可用的凭据。
SESSION_TOKEN_PATTERN = r"^[A-Za-z0-9_-]{43}$"  # noqa: S105  # 理由：校验正则，不是硬编码令牌。
SESSION_DIGEST_HEX_LENGTH = 64
# 内部平台取消连续输错冷却锁定，仅保留常量兼容既有引用。
LOGIN_FAILURE_LIMIT = 5
LOGIN_WAIT = timedelta(minutes=1)
# 已移除进程内 Argon2 2 并发闸门，保留常量兼容既有引用。
ARGON2_MAX_CONCURRENCY = 2
ARGON2_QUEUE_TIMEOUT_S = 1.0
# 列表最多一页 100 个，按内部编号游标翻页，避免全量载入。
ACCOUNT_PAGE_LIMIT = 100
# 密码哈希仅接受本平台生成的 Argon2id 编码；限制损坏行对验证资源的影响。
PASSWORD_HASH_MAX_CHARS = 512

# 放宽每账号并存会话上限至 256，避免多设备/多脚本频繁淘汰旧会话。
ACCOUNT_SESSION_LIMIT = 256
# Argon2id 存量编码的验证成本上限；256 MiB、10 轮、16 路，覆盖本票默认参数及合理旧参数。
MAX_ARGON_MEMORY_KIB = 262144
MAX_ARGON_TIME_COST = 10
MAX_ARGON_PARALLELISM = 16
