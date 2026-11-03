# 项目规则与配置

本文件记录项目级的具体要求和约束。

---

## GOAL

**项目整体目标**：

（首次需求录入时，如果此字段为空，agent 将通过 grill 流程与用户确定项目整体目标并填写到这里）
构筑一个AI Agent可用于调用的mcp服务器，用以隔离AI与SSH服务器，屏蔽SSH连接信息，命令过滤，操作记录，服务器节点管理。
ssh-mcp-server启动后，通过HTTP提供MCP服务，可由agent客户端通过mcp接入使用，通过name访问指定的服务器，在服务器上通过ssh执行命令，传输文件。支持ssh、scp、sftp。支持ssh key连接或密码连接。支持为服务器配置tag用以分类，支持分组服务器配置公共参数，如一类服务器使用相同的秘钥和端口，就可以在组开头配置default项，后续子项不配置即使用开头的default项，default项不跨组。

**参考项目**：
D:\Workspace\mcp\ref，为github上nodejs实现的类似功能项目，但是缺少对服务器的分组管理以及nodejs实现，希望重写一个python实现的，不过你可以参考其实现的优秀部分，以及一些我没想到的隐患点。

---

## 环境与兼容性

**目标环境**：

（如：浏览器、Node.js、桌面应用、移动应用等）
环境：uv， .\\.venv，venv版本python 3.14

**兼容性要求**：

（如：浏览器版本、操作系统、依赖版本等）
兼容性：兼容windows和linux环境使用，目标服务器也有windows和linux的，不过本地开发环境是windows

---

## 用户交付约定

**交付形式**：

（如：源代码、可执行文件、Web 应用、API 服务等）
可由命令行启动服务

**文档要求**：

（如：用户手册、API 文档、部署文档等）
用户使用文档

---

## 项目约定

**代码规范**：

（如：编码风格、命名约定、注释要求等）
编码风格和命名格式 PEP8
注释尽量简略在每个文件开头和类、函数、方法开头注释用法作用和入参代表什么(如果有的话)，形参后标注类型
使用pydantic控制类型和配置加载，配置文件使用json

**测试要求**：

（如：单元测试覆盖率、集成测试策略等）

**安全要求**：

（如：数据加密、身份验证、权限控制等）
一般ssh安全性即可，mcp http接入需要Bearer 认证

---

## 技术细节

**技术栈**：

（如：前端框架、后端框架、数据库、第三方库等）
python
paramiko？如有更好也可以
pydantic

**构建工具**：

（如：Webpack、Vite、Maven、Cargo 等）
uv

**构建命令**：

无具体限定，使用uv工具构建即可
```bash
# 开发构建
# （填写命令）

# 生产构建
# （填写命令）

# 运行测试
# （填写命令）
```

**构建产物目录**：

（如：dist/、build/、target/ 等，用于 .gitignore 和发布流程）
dist/

---

## 模型配置

**默认模型**：

（如：custom/gpt-6.1-sol，主 agent 使用的模型）

**思考强度映射**：

| 强度档位 | 实际配置 | 适用场景 |
|---|---|---|
| 低强度 | low | 简单的调研和搜索 |
| 标准强度 | medium | 实施 |
| 高强度 | high | 设计、审查、复杂的调试 |
| 超高强度 | xhigh | 架构设计、创新性设计、多模块联动、安全审查 |

（如果未在角色文件中指定模型，默认使用主 agent 的模型）

**Subagent 配置**（可选）：

可以为每个角色指定预配置的 subagent 名称（如 PI-Desktop 中的自定义 subagent），这些 subagent 已包含模型和思考强度配置：

| 角色 | Subagent 名称 | 说明 |
|---|---|---|
| 程序设计 | architect-gccode-61sol-xhigh | （示例：`architect-gpt6-sol-xhigh`）整体设计和任务实现设计共用，留空时使用角色文件默认配置 |
| UI 设计 | ui-designer-gccode-61sol-xhigh | （示例：`ui-designer-gpt6-sonnet-high`）留空时使用角色文件默认配置 |
| 代码实施 | fixer-gccode-61sol-high | （示例：`fixer-gpt6-terra-medium`）留空时使用角色文件默认配置 |
| 代码审查 | code-reviewer-gccode-61sol-xhigh | （示例：`code-reviewer-gpt6-sonnet-xhigh`）留空时使用角色文件默认配置 |
| 命令运行 | test-runner-gccode-61terra-high | （示例：`test-runner-gpt6-terra-low`）构建、测试、部署和验证共用，留空时使用角色文件默认配置 |
| 代码调研 | explorer-gccode-61sol-xhigh | （示例：`explorer-gpt6-terra-low`）留空时使用角色文件默认配置 |

注：留空或当前工具不支持自定义 subagent 时，按 `agents/roles/` 中的角色文件启动 subagent，使用主 agent 的模型和角色文件中的思考强度。

---

## 版本管理

**当前版本**：0.1.0

**版本文件路径**：

pyproject.toml
（如：package.json 中的 version 字段、Cargo.toml、pom.xml 等）

**CHANGELOG 路径**：CHANGELOG.md

---

## 部署配置

**部署模式**：

（如：手动部署、CI/CD、容器化部署等。留空表示不需要自动部署）

**部署命令**：

```bash
# （填写部署命令，或留空）
```

**部署验证**：

（如：健康检查 URL、验证脚本等）

---

## 凭据与密钥管理

**环境变量文件**：.env（不纳入 Git）

**示例配置文件**：.env.example（纳入 Git）

**禁止事项**：
- 不得在任何纳入 Git 的文件中写入密钥、凭据、访问令牌
- PROJECT_RULES.md 中只写变量名，不写实际值
