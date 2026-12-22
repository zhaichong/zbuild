# zbuild PDM 开放 API 接口文档

> 适用于内部其他系统、自动化脚本、CI/CD 流水线及前端应用直接调用 **Windchill PDM** 能力（测试连接、查目录、建订单文件夹、上传提测单文档）。

---

## 一、基础信息

- **默认服务地址**：`http://<zbuild-server>:8000`（示例：`http://192.168.18.30:8000`）
- **在线交互文档**：`GET /api/open/pdm/docs`
- **OpenAPI 3.0 规范（支持导入 Apifox / Postman / Swagger）**：`GET /api/open/pdm/openapi.json`
- **跨域支持**：`/api/open/pdm/*` 已默认开放 CORS，允许请求头 `Content-Type`、`Authorization`、`X-API-Key`。
- **上传大小限制**：单文件最大 `50 MB`。
- **编码格式**：统一使用 `UTF-8`。

---

## 二、认证与安全说明

所有业务接口均为**无状态调用**，不会读取 zbuild 浏览器界面中保存的个人 PDM 密码，也不依赖 Cookie。

### 1. PDM 账号认证（必选，二选一）

| 方式 | 格式 | 说明 |
|---|---|---|
| **HTTP Basic Auth（推荐）** | Header: `Authorization: Basic <base64(username:password)>` | `curl` 可直接使用 `-u "账号:密码"` |
| **请求体 / 表单字段** | `username` + `password`（或 `pdmUsername` + `pdmPassword`） | 适用于 JSON 或 `multipart/form-data` |

### 2. 服务端 API Key（可选）

若部署方在服务端配置了环境变量 `ZBUILD_PDM_API_KEY`，所有调用方需额外在请求头携带：

```http
X-API-Key: <你的API密钥>
```

未配置该环境变量时无需传入。

### 3. 目标 PDM 主机白名单

默认允许访问 `yarwardpdm.com.cn` 及内网私有 IP（RFC1918），禁止访问回环/保留地址（防 SSRF）。如需扩展允许的其他 PDM 域名，可在服务端配置环境变量 `ZBUILD_PDM_ALLOWED_HOSTS`（逗号分隔）。

---

## 三、接口总览

| 方法 | 路径 | 功能 | 推荐场景 |
|---|---|---|---|
| `POST` | `/api/open/pdm/preflight` | **只读预检**（检查已有目录、已有文档、重名风险与表单下拉项） | **上传前强烈推荐**（PDM 文件上传后无法删除） |
| `POST` | `/api/open/pdm/submit-order` | 一站式提交提测单（自动建/复用文件夹 + 上传或自动生成 Excel） | **首选写入接口**，一步完成全流程 |
| `POST` | `/api/open/pdm/folders` | 新建（或幂等复用）子文件夹 | 仅需预创建订单目录 |
| `POST` | `/api/open/pdm/documents` | 向指定文件夹上传文件并创建文档 | 已有目标文件夹 URL/OID，单独补传文档 |
| `POST` | `/api/open/pdm/folders/list` | 列出目标文件夹下的子文件夹/文档 | 检查订单目录是否已存在或检索内容 |
| `POST` | `/api/open/pdm/test` | 测试 PDM 账号认证与目标目录连通性 | 接入前联调自检 |
| `GET` | `/api/open/pdm/docs` | 在线 HTML 接口文档 | 浏览器查阅与分享 |
| `GET` | `/api/open/pdm/openapi.json` | OpenAPI 3.0 JSON | 导入 Apifox / Postman |

---

## 四、默认配置说明

以下参数在请求中**均为可选**，不传时自动采用默认值：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `pdmUrl` | `http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/homepage` | Windchill PDM 主页地址 |
| `folderUrl` | `http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&oid=OR%3Awt.folder.SubFolder%3A177680081&u8=1` | 默认父目录（2026年提测单）；跨年或切换产品时直接传新目录的浏览器地址即可 |
| `docType` | `wt.doc.WTDocument\|cn.com.ticedan` | Windchill 文档类型（提测单） |
| `testStage` | `特殊订单` | 业务字段：测试类型/阶段 |
| `productCategory` | `智慧病房` | 业务字段：产品分类 |
| `changeType` | `计算机软件更改` | 业务字段：更改类型 |

---

## 五、接口详情

### 0. 只读预检（上传前推荐）：`POST /api/open/pdm/preflight`

> **100% 只读操作**，不会创建任何文件夹、不会上传任何文件。由于 Windchill PDM 文件上传后普通账号无法删除，强烈建议自动化流程在调用 `submit-order` 之前先调用本接口确认 `canSubmit: true`。

#### 请求参数（`application/json` 或 `multipart/form-data`）

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `orderNo` | string | 条件必填 | 订单号，如 `2026-2417` |
| `hospitalName` | string | 条件必填 | 医院名称，如 `宣城市中心医院` |
| `file` / `fileBase64` + `fileName` | binary / string | 否 | 可选传入待上传文件，用于预检文件大小与 `.xlsx` 头及同名文档检查 |
| `folderName` / `docName` / `targetFolderOid` | string | 否 | 可选自定义目录名、文档名或显式指定复用目录 OID |
| `pdmUrl` / `folderUrl` / `docType` / `testStage` / `productCategory` / `changeType` | string | 否 | 覆盖默认配置并在线核对 Windchill 下拉选项合法性 |

#### 成功响应（HTTP 200）

```json
{
  "success": true,
  "readOnly": true,
  "canSubmit": true,
  "parentFolderTitle": "文件夹: 2026年提测单",
  "folderAction": "reuse",
  "folderName": "2026-2417-宣城市中心医院",
  "folderOid": "OR:wt.folder.SubFolder:195001234",
  "folderUrl": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?...",
  "candidateFolders": [{"oid": "OR:wt.folder.SubFolder:195001234", "name": "2026-2417-宣城市中心医院", "url": "..."}],
  "existingDocs": [],
  "duplicateDocFound": false,
  "docName": "2026-2417-宣城市中心医院医院提测单",
  "attributes": {"testStage": "特殊订单", "productCategory": "智慧病房", "changeType": "计算机软件更改"},
  "warnings": [],
  "message": "预检通过：将复用现有文件夹 [2026-2417-宣城市中心医院] 并上传 [...]"
}
```

---

### 1. 一站式提交提测单：`POST /api/open/pdm/submit-order`

自动在 `folderUrl` 指向的父目录下查找（支持兼容 `-` / 空格分隔符变体）或新建订单子文件夹，随后上传提测单文件并在该文件夹下创建「提测单」文档。

> **不可逆上传防呆保护**：
> - 目标文件夹内已存在同名文档时，默认返回 `400` 阻止重复上传（确需强制重传请显式传入 `allowDuplicateDoc: true`）；
> - 若父目录下存在多个同订单号候选文件夹且无精确匹配，会返回 `400` 提醒，请先调用 `/api/open/pdm/preflight` 选定后传 `targetFolderOid` 指定复用。

支持 **3 种请求模式**：
1. **`multipart/form-data` 上传文件**：直接上传自定义 `.xlsx`（或其他）提测单文件。
2. **`application/json` 传 Base64 文件**：通过 `fileBase64` + `fileName` 上传。
3. **`application/json` 不传文件（自动生成标准 Excel）**：只传 `orderNo` + `hospitalName` + `orderNotes`，服务端自动按官方模板 `template_test_order.xlsx` 生成标准提测单 Excel 并上传到 PDM。

#### 请求参数

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `orderNo` | string | 条件必填 | 订单号，如 `2026-2417`（未传自定义 `folderName` 或需自动生成 Excel 时必填） |
| `hospitalName` | string | 条件必填 | 医院名称，如 `宣城市中心医院` |
| `file` | binary | 否 | `multipart/form-data` 上传的文件 |
| `fileBase64` | string | 否 | JSON 模式下文件内容的 Base64 编码 |
| `fileName` | string | 否 | 配合 `fileBase64` 使用的文件名（如 `2026-2417-宣城市中心医院医院提测单.xlsx`） |
| `orderNotes` | string | 否 | 不传文件时，自动写入提测单 Excel `B12` 单元格的更改内容（支持 `\n` 换行） |
| `projects` | array | 否 | 不传文件且 `orderNotes` 为空时，用于填充更改项目，如 `[{"name":"yarward-web-frontend","branch":"main"}]` |
| `folderName` | string | 否 | 自定义订单文件夹名，不传时默认为 `{orderNo}{hospitalName}` |
| `docName` | string | 否 | 文档名称，不传时默认取上传文件名（不含扩展名） |
| `targetFolderOid` | string | 否 | 可选：显式指定复用的已有订单文件夹 OID（可由 `/api/open/pdm/preflight` 获取） |
| `allowDuplicateDoc` | boolean | 否 | 默认 `false`：目标文件夹已有同名文档时阻止重复上传；设为 `true` 允许强制上传 |
| `pdmUrl` / `folderUrl` | string | 否 | 覆盖默认 PDM 地址或目标父文件夹 URL |
| `docType` / `testStage` / `productCategory` / `changeType` | string | 否 | 覆盖文档类型与业务下拉框值 |

#### 成功响应（HTTP 200）

```json
{
  "success": true,
  "folderOid": "OR:wt.folder.SubFolder:195001234",
  "folderName": "2026-2417宣城市中心医院",
  "folderExisted": false,
  "folderUrl": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&oid=OR%3Awt.folder.SubFolder%3A195001234&u8=1",
  "docName": "2026-2417-宣城市中心医院医院提测单",
  "docOid": "OR:wt.doc.WTDocument:195001235",
  "fileName": "2026-2417-宣城市中心医院医院提测单.xlsx",
  "generatedExcel": false,
  "message": "已提交提测单 [2026-2417-宣城市中心医院医院提测单] 到 PDM 文件夹 [2026-2417宣城市中心医院]"
}
```

---

### 2. 创建 / 复用子文件夹：`POST /api/open/pdm/folders`

#### 请求体（`application/json`）

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `folderName` | string | 二选一 | 文件夹名称，如 `2026-2417宣城市中心医院` |
| `orderNo` + `hospitalName` | string | 二选一 | 未传 `folderName` 时自动拼接为 `{orderNo}{hospitalName}` |
| `reuseIfExists` | boolean | 否 | 默认 `true`：若同名文件夹已存在则直接复用并返回其 OID；设为 `false` 时同名会报错 |
| `pdmUrl` / `folderUrl` | string | 否 | 覆盖默认父文件夹地址 |

#### 成功响应（HTTP 200）

```json
{
  "success": true,
  "folderOid": "OR:wt.folder.SubFolder:195001234",
  "folderName": "2026-2417宣城市中心医院",
  "folderExisted": true,
  "folderUrl": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&oid=OR%3Awt.folder.SubFolder%3A195001234&u8=1",
  "message": "文件夹 [2026-2417宣城市中心医院] 已存在并复用"
}
```

---

### 3. 上传文件并创建文档：`POST /api/open/pdm/documents`

向指定 PDM 文件夹上传文件并创建 Windchill 文档。支持 `multipart/form-data`（`file` 字段）与 `application/json`（`fileBase64` + `fileName`）。

#### 请求参数

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `file` 或 (`fileBase64` + `fileName`) | binary / string | 是 | 待上传的文档文件 |
| `folderUrl` | string | 二选一 | 目标文件夹完整 URL（可直接用创建文件夹接口返回的 `folderUrl`） |
| `containerOid` + `folderOid` | string | 二选一 | 目标容器 OID 与文件夹 OID |
| `docName` | string | 否 | 文档名称，默认取文件名（不含后缀） |
| `docType` / `testStage` / `productCategory` / `changeType` | string | 否 | 文档类型及业务属性 |
| `allowDuplicateDoc` | boolean | 否 | 默认 `false`：目标文件夹已有同名文档时返回 `400` 阻止上传；设为 `true` 才强制创建 |

#### 成功响应（HTTP 200）

```json
{
  "success": true,
  "docOid": "OR:wt.doc.WTDocument:195001235",
  "docName": "2026-2417-宣城市中心医院医院提测单",
  "fileName": "2026-2417-宣城市中心医院医院提测单.xlsx",
  "folderOid": "OR:wt.folder.SubFolder:195001234",
  "folderUrl": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&oid=OR%3Awt.folder.SubFolder%3A195001234&u8=1",
  "message": "文档 [2026-2417-宣城市中心医院医院提测单] 创建成功"
}
```

---

### 4. 查询目录内容：`POST /api/open/pdm/folders/list`

#### 请求体（`application/json`）

| 参数名 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `folderUrl` | string | 否 | 目标文件夹 URL（默认「2026年提测单」） |
| `keyword` | string | 否 | 按名称不区分大小写模糊过滤 |
| `onlyFolders` | boolean | 否 | 默认 `false`；设为 `true` 时只返回子文件夹 |

#### 成功响应（HTTP 200）

```json
{
  "success": true,
  "folderUrl": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?...",
  "containerOid": "OR:wt.pdmlink.PDMLinkProduct:40252576",
  "folderOid": "OR:wt.folder.SubFolder:177680081",
  "total": 1,
  "items": [
    {
      "oid": "OR:wt.folder.SubFolder:195001234",
      "name": "2026-2417宣城市中心医院",
      "isFolder": true,
      "typeText": "文件夹",
      "url": "http://yarwardpdm.com.cn:8080/Windchill/app/#ptc1/tcomp/infoPage?ContainerOid=OR%3Awt.pdmlink.PDMLinkProduct%3A40252576&oid=OR%3Awt.folder.SubFolder%3A195001234&u8=1"
    }
  ]
}
```

---

### 5. 测试连接：`POST /api/open/pdm/test`

#### 请求体（`application/json`）

可传空对象 `{}`（配合 Basic Auth），或传入 `pdmUrl`、`folderUrl`、`username`、`password`。

#### 成功响应（HTTP 200）

```json
{
  "success": true,
  "title": "文件夹: 2026年提测单",
  "baseUrl": "http://yarwardpdm.com.cn:8080/Windchill",
  "containerOid": "OR:wt.pdmlink.PDMLinkProduct:40252576",
  "folderOid": "OR:wt.folder.SubFolder:177680081",
  "message": "PDM 连接成功：文件夹: 2026年提测单"
}
```

---

## 六、错误响应格式

| HTTP 状态码 | 场景 | 返回示例 |
|---|---|---|
| `400` | 参数缺失、PDM 认证失败（401）、权限不足（403）、目标地址非法、Windchill 返回校验错误 | `{"success": false, "message": "PDM 认证失败（401），请检查 PDM 账号和密码"}` |
| `401` | 服务端启用了 `ZBUILD_PDM_API_KEY` 且请求头 `X-API-Key` 缺失或错误 | `{"error": {"code": "http_error", "message": "Invalid or missing X-API-Key"}}` |
| `413` | 上传文件超过 50 MB | `{"error": {"code": "http_error", "message": "Request Entity Too Large"}}` |
| `500` | 服务端未预期异常 | `{"error": {"code": "internal_error", "message": "Internal server error"}}` |

---

## 七、多语言调用示例

### 1. cURL

```bash
# 方式 1：上传本地 Excel 文件到 PDM
curl -X POST "http://192.168.18.30:8000/api/open/pdm/submit-order" \
  -u "你的PDM账号:你的PDM密码" \
  -F "orderNo=2026-2417" \
  -F "hospitalName=宣城市中心医院" \
  -F "file=@2026-2417-宣城市中心医院医院提测单.xlsx"

# 方式 2：纯 JSON（不传文件，自动生成标准提测单 Excel 并上传）
curl -X POST "http://192.168.18.30:8000/api/open/pdm/submit-order" \
  -u "你的PDM账号:你的PDM密码" \
  -H "Content-Type: application/json" \
  -d '{"orderNo":"2026-2417","hospitalName":"宣城市中心医院","orderNotes":"1、看板首页模版修改"}'

# 查询目录
curl -X POST "http://192.168.18.30:8000/api/open/pdm/folders/list" \
  -u "你的PDM账号:你的PDM密码" \
  -H "Content-Type: application/json" \
  -d '{"keyword":"2026-2417","onlyFolders":true}'
```

### 2. Python (`requests`)

```python
import requests

BASE = "http://192.168.18.30:8000"
AUTH = ("你的PDM账号", "你的PDM密码")

# 方式 1：上传本地 Excel 提测单
with open("2026-2417-宣城市中心医院医院提测单.xlsx", "rb") as f:
    r = requests.post(
        f"{BASE}/api/open/pdm/submit-order",
        auth=AUTH,
        data={"orderNo": "2026-2417", "hospitalName": "宣城市中心医院"},
        files={"file": ("2026-2417-宣城市中心医院医院提测单.xlsx", f)},
        timeout=60,
    )
print(r.json())

# 方式 2：不传文件，自动按标准模板生成并上传
r2 = requests.post(
    f"{BASE}/api/open/pdm/submit-order",
    auth=AUTH,
    json={
        "orderNo": "2026-2417",
        "hospitalName": "宣城市中心医院",
        "orderNotes": "1、看板首页模版修改\n2、床头卡显示优化",
    },
    timeout=60,
)
print(r2.json())
```

### 3. JavaScript (`fetch`)

```javascript
// 浏览器 / Node 18+ 均可直接调用（已支持 CORS）
const form = new FormData()
form.append('orderNo', '2026-2417')
form.append('hospitalName', '宣城市中心医院')
form.append('file', excelFile) // File 或 Blob

const resp = await fetch('http://192.168.18.30:8000/api/open/pdm/submit-order', {
  method: 'POST',
  headers: {
    Authorization: 'Basic ' + btoa('你的PDM账号:你的PDM密码'),
  },
  body: form,
})
const result = await resp.json()
if (result.success) {
  console.log('上传成功，PDM 目录：', result.folderUrl)
} else {
  console.error('上传失败：', result.message)
}
```

---

## 八、常见问题

1. **新的一年（如 2027 年）目录变了怎么切？**
   在浏览器中打开 Windchill 的「2027年提测单」文件夹，复制地址栏完整 URL，调用接口时传入 `folderUrl` 即可（无需改服务端代码）。
2. **同一个订单号重复调用会报错吗？**
   - **文件夹**：`/api/open/pdm/submit-order` 与 `/api/open/pdm/folders`（默认 `reuseIfExists=true`）会自动兼容 `-` / 空格分隔符并复用已有订单文件夹；如果同一订单号下存在多个不同后缀的已有文件夹（如第一批/第二批），`submit-order` 会返回 `400` 提醒先调用 `/api/open/pdm/preflight` 后传 `targetFolderOid` 指定复用。
   - **文档（防重复上传）**：由于 PDM 文件上传后无法删除，当目标订单文件夹里**已存在同名文档**时，`submit-order` 和 `documents` 默认会返回 `400` 阻止重复上传；如确需上传新同名文档，需显式传 `allowDuplicateDoc: true`。
3. **支持导入到 Apifox / Postman 调试吗？**
   支持。直接导入 URL `http://192.168.18.30:8000/api/open/pdm/openapi.json` 即可生成全部接口与参数模板。
