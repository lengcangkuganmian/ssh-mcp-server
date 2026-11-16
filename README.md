# ssh-mcp-server

通过 Streamable HTTP 提供 SSH 访问的 MCP 服务。需要 Python >= 3.14 和已安装的 `uv`。

## 启动

在 PowerShell 中进入仓库目录，安装依赖并复制配置：

```powershell
uv sync --locked --python 3.14
Copy-Item .\.env.example .\.env
Copy-Item .\config.example.json .\config.json
Copy-Item .\config.inventory.example.json .\config.inventory.json
```

编辑 `.env`，设置自己的服务 Token：

```dotenv
SSH_MCP_BEARER_TOKEN=replace-with-your-own-random-token
```

Token 应为非空字符串，只包含 ASCII 字母、数字、`.`、`_`、`~`、`+`、`/`、`-`，末尾可带 `=`，不能包含空白。Token 必须通过环境变量或 `.env` 提供，不放入 JSON。

**复制样例后不能直接启动**：节点清单包含不存在的示例私钥 `./secrets/EXAMPLE_KEY`。请替换或删除相关私钥、口令配置（包括组内 `defaults` 中的配置），并填写真实节点信息；也可以先将 `config.inventory.json` 替换为空清单：

```json
{"groups": []}
```

启动服务：

```powershell
uv run --locked ssh-mcp-server --config .\config.json
```

在 MCP 客户端中选择 Streamable HTTP，配置地址 `http://127.0.0.1:8765/mcp`，并在每次请求中携带请求头 `Authorization: Bearer <服务Token>`。

## 配置文件

`config.json` 和 `config.inventory.json` 必须保存为 **UTF-8 无 BOM 的严格 JSON**，不能包含注释、尾随逗号或重复键；不接受未知字段。

### 服务配置：config.json

推荐的最小配置：

```json
{
  "inventory_file": "./config.inventory.json"
}
```

默认读取启动工作目录中的 `config.json`，可用 `--config` 指定其他文件。`inventory_file` 相对于**服务配置文件所在目录**解析。

其他可选服务字段见 `config.example.json`。例如，修改监听地址和端口：

```json
{
  "inventory_file": "./config.inventory.json",
  "http": {
    "host": "127.0.0.1",
    "port": 8765
  }
}
```

### 节点清单：config.inventory.json

根对象只包含 `groups` 数组；每组必填 `name` 和 `nodes`。每个节点需要 `name`、`host`、`username`，并至少提供 `password` 或 `private_key` 一种认证方式。组名不能重复，节点名须全局唯一。

密码认证示例，请替换主机和用户名：

```json
{
  "groups": [
    {
      "name": "my-servers",
      "nodes": [
        {
          "name": "my-node",
          "host": "YOUR_SSH_HOST",
          "username": "YOUR_SSH_USER",
          "password": {"env": "MY_SSH_PASSWORD"}
        }
      ]
    }
  ]
}
```

在 `.env` 中补充节点密码：

```dotenv
MY_SSH_PASSWORD=replace-with-your-ssh-password
```

密码支持 `{"env":"MY_SSH_PASSWORD"}` 或 `{"value":"实际密码"}`，二选一；推荐使用 `env` 避免在 JSON 中保存明文。引用的环境变量必须存在且非空。

私钥认证时，将节点中的 `password` 换为 `"private_key": "./secrets/my_key"`；加密私钥还需配置 `"passphrase": {"env":"MY_KEY_PASSPHRASE"}`，并在 `.env` 中设置对应口令。相对私钥路径以**节点清单所在目录**为基准，私钥文件须存在且可读取。

节点可选字段包括 `port`（默认 `22`）、`encoding`（默认 `utf-8`）、`os_type`（`linux` 或 `windows`）、`tags` 和 `description`。组内可用 `defaults` 设置公共节点字段，节点显式字段覆盖组内默认值。

### 环境文件：.env

默认从**启动工作目录**读取 `.env`，可用 `--env-file` 指定其他文件：

```powershell
uv run --locked ssh-mcp-server --config .\config.json --env-file .\.env
```

进程环境变量优先于 `.env`。修改 Token、环境变量或服务配置后，重启服务生效。
