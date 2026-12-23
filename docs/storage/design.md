# qulab.storage 设计文档

## 概述

`qulab.storage` 统一管理数据集、文档和附件。实验运行通过 `Archive` 归档。
远程客户端和服务端通过 `qulab.storage._zmq` 管理连接和证书。

## 设计目标

1. **统一存储接口** - 提供一致的 API 用于文档和数据集存储
2. **本地与远程透明访问** - 相同的代码适用于本地和远程存储
3. **内容寻址存储** - 使用 SHA1 哈希实现数据去重
4. **版本控制** - 支持文档版本链
5. **标签系统** - 灵活的数据组织和查询
6. **配置与代码管理** - 内容寻址存储配置和代码，支持复用和追溯

## 核心概念

### 数据实体统一

| 现有概念 | 说明 | 新设计 |
|---------|------|--------|
| Report (executor) | 工作流执行报告，含状态、参数、原始数据 | **Document** - 通用文档存储 |
| Record (scan) | 扫描数据，含多维数组、配置、元数据 | **Dataset** - 扩展已有 Dataset |
| BufferList (scan) | 多维数组数据存储 | **Array** - 专用数组存储 |
| Config | 实验配置参数 | **Config** - 内容寻址配置存储 |
| Script | 实验/分析代码 | **Script** - 内容寻址代码存储 |
| - | 长文本内容（带插图的Markdown等） | **Content** - 内容寻址长文本存储 |
| - | 文件附件（图片、PDF、视频等） | **Attachment** - 内容寻址附件存储 |

### 存储模式

所有存储支持两种模式：

1. **LocalStorage** - 本地文件系统直接访问
2. **RemoteStorage** - 通过 ZMQ API 访问远程服务器

## 架构设计

### 模块结构

```
qulab/storage/
├── __init__.py              # 公共 API 导出
├── base.py                  # 抽象基类定义 (Storage)
├── local.py                 # LocalStorage 实现
├── remote.py                # RemoteStorage 实现 (ZMQ client)
├── server.py                # StorageServer 实现 (ZMQ server)
├── document.py              # Document 类 (原 Report)
├── dataset.py               # Dataset 类 (扩展原 scan.record)
├── array.py                 # Array 类 (原 BufferList)
├── chunk.py                 # 内容寻址块存储
├── file.py                  # 文件格式 (已有)
├── cli.py                   # CLI 命令
└── models/                  # SQLAlchemy ORM 模型
    ├── __init__.py
    ├── base.py              # 基类和会话管理
    ├── config.py            # Config 模型 (内容寻址配置)
    ├── dataset.py           # Dataset 模型
    ├── document.py          # Document 模型
    ├── file.py              # File/FileChunk 模型
    ├── script.py            # Script 模型 (内容寻址代码)
    ├── tag.py               # Tag 模型
    └── attachment.py        # Attachment 模型 (内容寻址附件存储)
```

### 核心类设计

#### Storage (base.py)

抽象基类定义所有存储实现的通用接口：

```python
class Storage(ABC):
    @property
    @abstractmethod
    def is_remote(self) -> bool: ...

    # Document API
    @abstractmethod
    def create_document(self, name, data, state, tags, **meta) -> DocumentRef: ...
    @abstractmethod
    def get_document(self, id: int) -> Document: ...
    @abstractmethod
    def get_latest_document(self, name: str, state: Optional[str] = None) -> Optional[DocumentRef]: ...
    @abstractmethod
    def query_documents(self, **filters) -> Iterator[DocumentRef]: ...
    @abstractmethod
    def count_documents(self, **filters) -> int: ...

    # Dataset API
    @abstractmethod
    def create_dataset(self, name, description) -> DatasetRef: ...
    @abstractmethod
    def get_dataset(self, id: int) -> Dataset: ...
    @abstractmethod
    def query_datasets(self, **filters) -> Iterator[DatasetRef]: ...
    @abstractmethod
    def count_datasets(self, **filters) -> int: ...
```

#### LocalStorage (local.py)

本地文件存储实现，使用 SQLite 存储元数据，文件系统存储数据：

```python
class LocalStorage(Storage):
    def __init__(self, base_path: str | Path, db_url: Optional[str] = None):
        # 初始化目录结构
        # - base_path/documents/  # 文档存储
        # - base_path/datasets/   # 数据集存储
        # - base_path/chunks/     # 内容寻址块存储
        # - base_path/storage.db  # SQLite 数据库
```

#### Document (document.py)

通用文档存储类：

```python
@dataclass
class Document:
    id: Optional[int]
    name: str
    meta: dict
    ctime: datetime
    mtime: datetime
    atime: datetime
    tags: List[str]
    state: str  # 'ok', 'error', 'warning', 'unknown'
    version: int
    parent_id: Optional[int]  # 版本链
    _data: Optional[dict] = None  # 延迟加载的文档数据
    _chunk_hash: Optional[str] = None
    _script: Optional[str] = None  # 延迟加载的分析代码
    _script_hash: Optional[str] = None
    _storage: Optional[LocalStorage] = None  # 用于延迟加载

    # 数据访问（延迟加载）
    @property
    def data(self) -> dict: ...

    # 代码访问（延迟加载）
    @property
    def script(self) -> Optional[str]: ...
    @property
    def script_hash(self) -> Optional[str]: ...
```

**设计说明：**
- `data`: 文档数据，内容寻址存储，延迟加载
- `script` / `script_hash`: 分析代码，内容寻址存储，延迟加载
- `_storage` 和 `_chunk_hash` 引用用于延迟加载时访问 chunk 存储
- 延迟加载优点：访问文档元数据时不会加载大量数据
- 适合存储生成此文档的分析/处理代码

#### Dataset (dataset.py)

数据集存储类：

```python
class Dataset:
    def __init__(self, id: Optional[int], storage: LocalStorage, name: str = ""):
        self.id = id
        self.storage = storage
        self.name = name
        self._description: Optional[dict] = None
        self._arrays: Dict[str, Array] = {}
        self._config: Optional[dict] = None  # 延迟加载的配置
        self._config_hash: Optional[str] = None
        self._script: Optional[str] = None  # 延迟加载的代码
        self._script_hash: Optional[str] = None

    # 数组操作
    def keys(self) -> List[str]: ...
    def get_array(self, key: str) -> Array: ...
    def create_array(self, key: str, inner_shape: tuple) -> Array: ...
    def append(self, position: tuple, data: dict) -> None: ...
    def append_many(self, rows, *, batch_size=512, max_bytes=16777216) -> int: ...
    def flush(self) -> None: ...

    # 配置访问（延迟加载）
    @property
    def config(self) -> Optional[dict]: ...
    @property
    def config_hash(self) -> Optional[str]: ...

    # 代码访问（延迟加载）
    @property
    def script(self) -> Optional[str]: ...
    @property
    def script_hash(self) -> Optional[str]: ...
```

**设计说明：**
- `config` / `config_hash`: 实验配置参数，内容寻址存储，延迟加载
- `script` / `script_hash`: 数据采集代码，内容寻址存储，延迟加载
- 哈希值存储在数据库中，实际内容存储在 chunk 文件

#### Array (array.py)

多维数组存储类：

```python
class Array:
    BUFFER_SIZE = 1000  # 内存缓冲区大小

    def __init__(self, name: str, storage: LocalStorage, dataset_id: int, ...):
        self.name = name
        self.storage = storage
        self.dataset_id = dataset_id
        self._buffer: List[Tuple[Tuple, Any]] = []
        self._lock = Lock()
        self.lu: tuple = ()  # 左下边界
        self.rd: tuple = ()  # 右上边界
        self.inner_shape: tuple = ()

    def append(self, pos: tuple, value: Any, dims: Optional[tuple] = None): ...
    def flush(self) -> None: ...
    def iter(self) -> Iterator[Tuple[Tuple, Any]]: ...
    def at(self, position: tuple): ...
    def toarray(self, *, masked: bool = False) -> np.ndarray: ...
    def __getitem__(self, slice_tuple): ...
```

### 数据模型

#### Config 模型

配置数据使用内容寻址存储，相同配置只存储一次：

```sql
CREATE TABLE configs (
    id INTEGER PRIMARY KEY,
    config_hash VARCHAR(40) UNIQUE INDEX,  -- SHA1 hash
    size INTEGER,
    ref_count INTEGER DEFAULT 0,  -- 引用计数
    ctime DATETIME DEFAULT CURRENT_TIMESTAMP,
    atime DATETIME DEFAULT CURRENT_TIMESTAMP
);
```

**设计说明：**
- `config_hash`: 配置的 SHA1 哈希，用于内容寻址
- `ref_count`: 引用计数，跟踪有多少 Dataset 引用此配置
- 配置内容存储在 `chunks/` 目录下，使用 lzma 压缩的 JSON 格式
- 延迟加载：配置内容按需从 chunk 文件加载

#### Script 模型

代码脚本同样使用内容寻址存储：

```sql
CREATE TABLE scripts (
    id INTEGER PRIMARY KEY,
    script_hash VARCHAR(40) UNIQUE INDEX,  -- SHA1 hash
    size INTEGER,
    language VARCHAR DEFAULT 'python',  -- python, javascript, etc.
    ref_count INTEGER DEFAULT 0,  -- 引用计数
    ctime DATETIME DEFAULT CURRENT_TIMESTAMP,
    atime DATETIME DEFAULT CURRENT_TIMESTAMP
);
```

**设计说明：**
- `script_hash`: 代码的 SHA1 哈希，用于内容寻址
- `language`: 编程语言标识，支持多语言脚本
- `ref_count`: 引用计数，跟踪有多少 Dataset/Document 引用此脚本
- 脚本内容存储在 `chunks/` 目录下，使用 lzma 压缩的文本格式

#### Attachment 模型

附件系统支持多对多关系，一个附件可被多个 Dataset/Document 共享引用：

```sql
CREATE TABLE attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thumbnail_hash VARCHAR(40),
    name VARCHAR NOT NULL,              -- 原始文件名
    mime_type VARCHAR NOT NULL,         -- MIME 类型
    chunk_hash VARCHAR(40) INDEX,       -- SHA1 哈希 (内容寻址)
    size INTEGER,                       -- 文件大小（字节）
    meta JSON DEFAULT '{}',             -- 可选元数据
    ctime DATETIME DEFAULT CURRENT_TIMESTAMP,
    atime DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Dataset-Attachment 关联表（多对多）
CREATE TABLE dataset_attachments (
    dataset_id INTEGER REFERENCES datasets(id),
    attachment_id INTEGER REFERENCES attachments(id),
    PRIMARY KEY (dataset_id, attachment_id)
);

-- Document-Attachment 关联表（多对多）
CREATE TABLE document_attachments (
    document_id INTEGER REFERENCES documents(id),
    attachment_id INTEGER REFERENCES attachments(id),
    PRIMARY KEY (document_id, attachment_id)
);
```

**设计说明：**
- `chunk_hash`: 附件内容的 SHA1 哈希，用于内容寻址存储
- `mime_type`: MIME 类型，用于正确的内容渲染（如 image/png, application/pdf）
- **内容去重**：相同内容的附件只存储一次，通过哈希实现
- **多对多关系**：一个附件可关联多个 Dataset/Document，支持复用
- 附件数据存储在 `chunks/` 目录下，使用内容寻址
- 支持任意文件类型：图片、PDF、视频、数据文件等

**引用协议：**
- Markdown 中使用 `attachment://{id}` 协议引用附件
- 渲染时自动替换为实际的数据 URL 或文件路径

#### Document 模型

```sql
CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    name VARCHAR INDEX,
    state VARCHAR DEFAULT 'unknown',
    version INTEGER DEFAULT 1,
    parent_id INTEGER REFERENCES documents(id),
    chunk_hash VARCHAR(40) INDEX,  -- SHA1 hash (data content)
    chunk_size INTEGER,
    content_hash VARCHAR(40) INDEX,  -- SHA1 hash (long text content)
    content_type VARCHAR DEFAULT 'text/markdown',  -- MIME type
    script_id INTEGER REFERENCES scripts(id),  -- 关联的分析代码
    meta JSON DEFAULT '{}',
    ctime DATETIME DEFAULT CURRENT_TIMESTAMP,
    mtime DATETIME DEFAULT CURRENT_TIMESTAMP,
    atime DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 复合索引：优化"查找给定 name 的最新 Document"查询
CREATE INDEX ix_documents_name_ctime ON documents(name, ctime);

CREATE TABLE document_tags (
    item_id INTEGER REFERENCES documents(id),
    tag_id INTEGER REFERENCES tags(id),
    PRIMARY KEY (item_id, tag_id)
);
```

**更新说明：**
- 新增 `content_hash` 字段，存储长文本内容（如带插图的 Markdown）的 SHA1 哈希
- 新增 `content_type` 字段，标识内容 MIME 类型（默认 text/markdown）
- 新增 `script_id` 字段，关联 Script 模型，用于存储生成此文档的分析代码
- 注意：`chunk_hash` 用于存储结构化数据字典，`content_hash` 专门用于长文本内容
- 新增复合索引 `ix_documents_name_ctime`，优化"查找给定 name 的最新 Document"查询性能
- 查询默认按 `ctime DESC` 排序，返回最新的文档优先

#### Dataset 模型

```sql
CREATE TABLE datasets (
    id INTEGER PRIMARY KEY,
    name VARCHAR INDEX,
    description JSON,
    owner_run VARCHAR UNIQUE,
    machine VARCHAR INDEX,
    sample VARCHAR INDEX,
    config_id INTEGER REFERENCES configs(id),  -- 关联的配置
    script_id INTEGER REFERENCES scripts(id),  -- 关联的采集代码
    content_hash VARCHAR(40) INDEX,  -- SHA1 hash (long text content)
    content_type VARCHAR DEFAULT 'text/markdown',  -- MIME type
    ctime DATETIME DEFAULT CURRENT_TIMESTAMP,
    mtime DATETIME DEFAULT CURRENT_TIMESTAMP,
    atime DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 复合索引：优化"查找给定 name 的最新 Dataset"查询
CREATE INDEX ix_datasets_name_ctime ON datasets(name, ctime);

CREATE TABLE arrays (
    id INTEGER PRIMARY KEY,
    dataset_id INTEGER REFERENCES datasets(id),
    name VARCHAR NOT NULL,
    file_path VARCHAR NOT NULL,
    inner_shape JSON,
    lu JSON,  -- 左下边界
    rd JSON,  -- 右上边界
    pattern JSON,       -- 数组生成模式（linspace/logspace/arange/full）
    storage_type VARCHAR DEFAULT 'data'
);
CREATE INDEX ix_array_dataset_name ON arrays(dataset_id, name);
CREATE TABLE array_records (
    array_id INTEGER NOT NULL REFERENCES arrays(id),
    stop BIGINT NOT NULL,
    length BIGINT NOT NULL,
    checksum BIGINT NOT NULL,
    position VARCHAR,  -- 扫描位置的前缀
    first_idx BIGINT NOT NULL,
    span INTEGER NOT NULL,
    layout VARCHAR NOT NULL,
    checks BLOB NOT NULL,
    codec VARCHAR NOT NULL DEFAULT 'none',
    raw_length BIGINT,
    PRIMARY KEY (array_id, stop)
);
CREATE INDEX ix_array_position ON array_records(array_id, position, first_idx, stop);
```

**更新说明：**
- 新增 `content_hash` 字段，存储长文本内容（如带插图的 Markdown）的 SHA1 哈希
- 新增 `content_type` 字段，标识内容 MIME 类型（默认 text/markdown）
- 新增 `config_id` 字段，关联 Config 模型，用于存储实验配置参数
- 新增 `script_id` 字段，关联 Script 模型，用于存储数据采集代码
- 新增 `pattern` 字段，存储数组生成模式的 JSON 参数（如 linspace 的 start/stop/num）
- `storage_type` 取值包括 `pattern`（生成式坐标）、`data`（原有数据流或独立数组）、`fixed`（其他独立标量）、`numeric`（独立数值数组）和 `indexed`（分块扫描流）。
- 模式存储可大幅减少存储空间（如 1M 点的 linspace 仅需存储 3 个参数）
- 新增复合索引 `ix_datasets_name_ctime`，与 Document 保持一致，优化查询性能
- 查询默认按 `ctime DESC` 排序，返回最新的数据集优先

#### Array 存储模式

Array 支持两种存储模式：

**1. 位置相关模式 (append-based)**
- 使用 `append()` 方法追加数据
- 适用于扫描数据、实验结果等位置相关的多维数据
- 数据按 `(position, value)` 格式存储

**2. 独立数组模式 (set_array)**
- 使用 `set_array()` 方法存储
- 适用于坐标轴、偏置点表等位置无关的数组
- 对 linspace/logspace/arange/full 候选模式逐字节验证重建结果，一致时只存参数

```python
# 位置相关模式 - 扫描数据
ds.append(position=(0, 0), data={'frequency': 5e9, 'amplitude': 0.5})
ds.append(position=(0, 1), data={'frequency': 5.01e9, 'amplitude': 0.6})

# 独立数组模式 - 坐标轴（自动检测为 linspace）
ds.set_array('frequency_axis', np.linspace(5e9, 5.1e9, 101))
ds.set_array('bias_points', np.linspace(-1, 1, 51))

# 独立数组模式 - 随机数据（存储为完整数据）
ds.set_array('noise', np.random.rand(1000))
```

### 内容寻址存储

数据使用 SHA1 哈希进行内容寻址存储：

```
chunks/
├── aa/
│   └── bb/
│       └── aabbccdd...  (完整哈希作为文件名)
├── cc/
│   └── dd/
│       └── ccddeeff...  (完整哈希作为文件名)
```

#### Config 存储格式

配置数据存储为 **lzma 压缩的 JSON**：

```python
# 存储流程
config_dict -> JSON -> bytes -> lzma.compress() -> chunk

# 读取流程
chunk -> lzma.decompress() -> bytes -> JSON -> config_dict

# 示例
config = {"freq": 5e9, "power": -10, "nested": {"a": 1}}
config_bytes = lzma.compress(json.dumps(config, sort_keys=True).encode())
config_hash = sha1(config_bytes).hexdigest()  # 用于寻址
```

**设计理由：**
- `sort_keys=True` 确保相同配置字典产生相同的 JSON，实现去重
- lzma 压缩减少存储空间，配置数据通常有高压缩率
- SHA1 基于压缩后的数据计算，确保内容寻址准确性

#### Script 存储格式

脚本代码存储为 **lzma 压缩的文本**：

```python
# 存储流程
code -> bytes -> lzma.compress() -> chunk

# 读取流程
chunk -> lzma.decompress() -> bytes -> code

# 示例
code = "import numpy as np\nprint(np.sin(0.5))"
script_bytes = lzma.compress(code.encode('utf-8'))
script_hash = sha1(script_bytes).hexdigest()  # 用于寻址
```

#### 引用计数管理

Config 和 Script 使用引用计数跟踪使用情况：

```python
# 创建 Dataset 时递增引用计数
config.ref_count += 1
script.ref_count += 1

# 删除 Dataset 时递减引用计数
config.ref_count -= 1
script.ref_count -= 1

# 当 ref_count 为 0 时，可以考虑清理 chunk 文件（可选）
```

优势：
- 自动去重：相同内容只存储一次
- 数据完整性验证：SHA1 哈希验证
- 支持大文件分块：通过 chunk 机制
- 引用追踪：通过 ref_count 管理生命周期

## 远程访问

### ZMQ 协议

使用 ZMQ ROUTER/DEALER 模式实现异步 RPC：

**请求格式：**
```python
{
    "method": "document_create",
    "name": "...",
    "data": {...},
    "state": "...",
    "tags": [...],
    "meta": {...}
}
```

**响应格式：**
```python
{
    "result": ...  # 或 {"error": "..."}
}
```

### API 列表

- `document.create` - 创建文档（支持 script 参数）
- `document.get` - 获取文档
- `document.get_latest` - 获取指定名称的最新文档
- `document.query` - 查询文档
- `document.count` - 计数文档
- `document.delete` - 删除文档
- `dataset.create` - 创建数据集（支持 config 和 script 参数）
- `dataset.get` - 获取数据集
- `dataset.query` - 查询数据集
- `dataset.count` - 计数数据集
- `dataset.append` - 追加数据
- `dataset.delete` - 删除数据集
- `array.getitem` - 获取数组元素
- `array.iter` - 迭代数组
- `config.load` - 加载配置（内容寻址）
- `script.load` - 加载代码（内容寻址）

## 配置

```ini
# qulab.ini
[storage]
data = ~/.qulab/storage          # 默认存储路径
server_port = 6789               # 默认服务器端口

[storage.server]
host = 127.0.0.1
port = 6789
```

## 旧存储接口的退役范围

新代码使用 `qulab.storage.Document` 保存报告，使用 `qulab.storage.Dataset` 保存测量数据。
实验运行通过 `Archive` 归档。详见[核心模块重构提案](../architecture.rst)。

- `qulab.executor.storage` 随旧执行器退役。无需为废弃工作流迁移报告或维护旧索引。
- `qulab.scan.record` 及其查询服务已删除。旧记录号不会映射到新数据集 ID。
- 统一存储自身的版本升级、校验、备份和恢复继续保留。

## 性能考虑

### SQLite WAL 模式

本地存储使用 SQLite 的 WAL (Write-Ahead Logging) 模式，提供更好的并发性能：

- 允许读取和写入同时进行
- 减少数据库锁定错误
- 提高多线程/多进程访问的稳定性

WAL 模式在存储初始化时自动启用，无需额外配置。

### 扫描写入与可见性

每个字段一个文件，SQLite 的 `array_records` 给出块的文件范围、末轴起点、点数及数据描述。布尔、整数、浮点和复数数组按 C 序写入，保留 dtype 和字节序。数值样本仅含原始元素、可选的位掩码和贡献计数。全有效掩码省略，常量计数只写一次。无法表示成普通数值样本的 Python 对象继续使用单点 dill 编码。

同一批内只合并末轴正向相邻且布局一致的点。换行、跳点、重复位置、类型或掩码布局变化会产生新块。普通块最多 1,024 点且不超过 1 MiB。单个样本超过 1 MiB 时独占一块，按 1 MiB 分页校验。索引及样本均有 CRC32。独立数值数组优先验证生成式坐标，其余按连续页保存。

1. `Dataset.append` 使用单点批次，`append_many` 默认每 512 点或累计 16 MiB 提交一次。独立创建的 `Array` 仍使用原有内存缓冲区。
2. 在数据库事务中先更新父数据集的修改时间，核对创建时间，串行化同一库内的 SQLite 写入。按字段读取已提交的边界，检查整批的位置维数及样本形状。扫描维数独立于单点样本维数。为兼容早期调用，预声明的 `(1,)` 可以接收标量，第一条实际记录确定后续样本形状。
3. 向文件末尾追加，逐文件执行 flush 和 fsync，再把每条记录的扫描位置、结束偏移量、字节数和 CRC32 与数组边界一同提交。仅在提交成功后刷新当前写入者的缓存。
4. 文件系统与 SQLite 没有跨介质原子事务。写入中断可能留下未引用文件、尾部字节或间隙。读取只依赖已提交的字节范围，后续写入从物理文件尾继续。检查工具报告已知文件中的异常，不自动截断或清理。对掉电、文件系统损坏等故障仍需要备份。

删除普通数据集先完成数据库事务并扣减共享配置和脚本的引用计数，随后删除私有数组文件。被其他对象引用的内容块会保留。

### 实验与普通数据集共用存储

`Archive(LocalStorage(root))` 在同一个 `storage.db` 中维护运行日志、计划、尝试、检索目录和结果索引。创建 Run 时分配唯一的原生 Dataset，`datasets.owner_run` 记录其归属。实验字段以逻辑 step 为一维扫描位置，样本内维度由实验计划解释。实验的 `fields` 表按尝试定位同一份数据的 `(array_id, stop)` 和类型，不再另存测量值。

在执行前独立提交尝试记录。后续发布在同一条 SQLite 连接和同一事务中完成数组索引、字段引用和尝试状态更新。归档封存时只合并位置及物理字节都连续的索引，并更新字段引用，不重写文件。已打开的数组按其原有字节上界裁剪合并后的块。整批导入也走同一个写入器，所有成员共用提交边界。

实验的结果字段由归档层管理。原生 Dataset 可以查询及读取，直接追加、替换数组或删除会被拒绝。普通 Dataset 仍然可以独立创建、追加和删除。`owner_run` 只连接 Run ID。采集机台 `machine` 与样品 `sample` 各有独立索引，可跨 Run 检索。

### 读取优化

- 每个已索引数组句柄记录可见的最大结束偏移。其他写入者提交后，重新打开数据集取得更新的快照。
- `at(position)` 用 `(array_id, position, first_idx, stop)` 查找该位置最后一条已提交记录，只读这一段并校验 CRC32。迭代按文件顺序检查每条记录，保留重复点。
- 扫描流的普通切片会先构造完整网格。独立数值数组的首轴整数和步长为 1 的首轴切片仅读取相交页。稀疏扫描可按块迭代，或使用 `toarray(masked=True)` 区分空洞和零。
- 查询文档与数据集引用时只投影 ID 和名称，按创建时间和 ID 降序稳定分页。加载文档、数据集和附件时可用 `track_access=False` 省去访问时间写入。访问时间的变化不会改变修改时间。

### 查询优化

**最常用的查询模式 - 获取最新文档：**

```python
# 获取指定名称的最新文档（使用复合索引优化）
latest = storage.get_latest_document(name="calibration")

# 等效的 SQL 查询（使用复合索引 ix_documents_name_ctime）
SELECT * FROM documents
WHERE name = 'calibration'
ORDER BY ctime DESC
LIMIT 1;
```

**复合索引设计：**
- `ix_documents_name_ctime(name, ctime)`: 优化 Document 的"按名称查找最新"查询
- `ix_datasets_name_ctime(name, ctime)`: 优化 Dataset 的"按名称查找最新"查询
- 两个查询都默认按 `ctime DESC` 排序，返回最新的记录优先

### 存储优化

- lzma 压缩减少存储空间
- 内容寻址避免重复数据
- 文件分片支持大文件
- **配置/代码去重**：相同配置和代码只存储一次，通过引用计数管理生命周期

### 配置与代码管理优化

**去重效率：**
- 配置使用 SHA1(lzma(JSON)) 作为哈希，确保相同配置产生相同哈希
- 代码使用 SHA1(lzma(code)) 作为哈希，确保相同代码产生相同哈希
- 引用计数跟踪使用情况，支持清理未引用的 chunk

**延迟加载：**
- 文档数据 (`data`)、配置 (`config`) 和代码 (`script`) 按需加载，减少内存占用
- 数据库只存储哈希值，查询效率高
- 适合存储大型数据、配置和代码文件
- 访问文档元数据（如 `name`, `tags`, `state`）时不会触发数据加载

## 安全考虑

- 内容块沿用原有 SHA1 内容键，先写入临时文件再发布。读取及命中去重时验证文件内容。哈希和 CRC32 用于检测字节损坏，无法证明数据来源。
- 本地文档和非数值对象仍然使用 pickle 或 dill，远程传输也会反序列化 Python 对象。仅打开可信来源的库，远程接口只对可信客户端和服务端开放。
- `verify_storage(path, full=True)` 在默认 SQLite 布局下只读检查数据库、引用、内容块和索引记录，无需反序列化测量对象。操作示例见[使用文档](usage.md)。

## 内容渲染

### ContentRenderer

支持渲染包含附件引用的 Markdown 内容：

```python
from qulab.storage import ContentRenderer

# 创建渲染器
renderer = ContentRenderer(storage)

# 渲染 Markdown，自动替换 attachment:// 协议
html = renderer.render_html("""
# 实验报告

## 结果

![频谱图](attachment://123)

数据详情见附件 [原始数据](attachment://124)。
""")

# 提取内容中的所有附件引用
attachment_ids = renderer.extract_attachments(content)
# 返回: [123, 124]

# 获取附件数据 URL
url = renderer.get_attachment_url(123, format="data")
# 返回: "data:image/png;base64,iVBORw0KGgo..."
```

**支持的渲染格式：**
- `render_markdown()`: 渲染 Markdown，替换 attachment:// 为数据 URL
- `render_html()`: 转换为 HTML，嵌入图片附件
- `get_attachment_url(format="data")`: 获取 base64 数据 URL
- `get_attachment_url(format="path")`: 获取文件系统路径
- `get_attachment_url(format="link")`: 获取 HTTP 链接（需配置 base_url）

## 本地库维护

- SQLite 的 `attachment_links` 视图对显式关联和正文引用取并集。最后一个所有者移除时，事务同时删除附件记录、把原件和预览键加入待回收表。提交后或下次可写打开时，在写锁内再次检查所有内容引用，随后回收无引用的块。上传后尚未绑定的附件由调用方保留，取消上传可显式删除。
- 数值块在 `array_records` 存储物理范围、编码与原始长度。压缩块按 1 MiB 分页，记录每页物理大小和 CRC。读取按需解码，校验范围描述和所读页面。大数组转码按页进行。原有非数值对象的序列化保持不变。
- `PRAGMA user_version` 管理 SQLite 版本。统一库的附加元数据在首次写入模式打开时补齐。跨布局迁移、数值转码和恢复使用独立临时目录，校验通过才发布。未来版本会拒绝降级写入。
- 备份用 SQLite 快照捕获已提交的 WAL 内容，按索引中的物理上界复制数组。数据库按 64 KiB、数据文件按最多 4 MiB 分段，追加时优先复用旧分段边界。仓库按编码和原始内容 SHA-256 寻址。每次最后发布完整文件清单，恢复无需逐级重放差异。增量节省写入量和容量，当前每次仍扫描源库。

参见[操作指南](usage.md)和[多节点存储评估](distributed.md)。集群方案仅供评审。附件元数据的复杂查询和共享缓存仍待评估。
