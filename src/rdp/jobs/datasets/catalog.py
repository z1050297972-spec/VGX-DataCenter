"""导航目录登记（领域层，11 Q3/Q7、12 L7）；只保存已批准规则，不读取用户配置。

两表是导航协议的一部分，改动须随规则评审；不可由部署配置静默改变扫描边界。
标准库 frozen dataclass、tuple 和 frozenset 足够表达这些固定规则。
"""

from typing import Final

DATASET_DIRNAME: Final = "数据集"
# 创建和工具声明可用的兜底格式，与磁盘目录结构无关。
SOURCE_FORMATS: Final = ("lerobot", "mcap", "archives", "pika_native", "hdf5", "agibot_native")
# 12 L7 比旧手册多一个已移除目录；只识别其名字，不进入目录读取。
NON_DATASET_DIRECTORIES: Final = frozenset({"索引", "文档", "工具", "解压样本", "已移除"})
# 三份读取文件与第四份来源读取来自 M1-01；附加JSON不参与扫描。
REQUIRED_DOCUMENTS: Final = ("原始路径.json", "数据集信息.json", "子任务.json")
PROVENANCE_DOCUMENT: Final = "来源.json"
RESCAN_TYPE: Final = "dataset_rescan"
RESCAN_NAME: Final = "重新扫描数据集"
# M1-02与第03张提交接口共用的永久类型键。
SIZING_TYPE: Final = "dataset_sizing"
SIZING_NAME: Final = "统计数据集大小"
# 0010 最大单文件约14 MB、全导航JSON约38 MB；留余量并限制恶意/意外输入占用。
MAX_DOCUMENT_BYTES: Final = 32 * 1024 * 1024
MAX_SCAN_ENTRIES: Final = 10_000
MAX_ENTRY_MEMBERS: Final = 100_000
