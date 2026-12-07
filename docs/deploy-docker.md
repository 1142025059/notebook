# 部署策略与 Docker 实操（notebook 项目）

> 面向后端视角：只关心「怎么把服务跑起来、数据放哪、怎么更新」，不展开 namespace / cgroup / 联合文件系统等内核细节。

## 一、先看这个项目的三个硬约束

| 特征 | 现状 | 对部署的直接影响 |
| --- | --- | --- |
| 数据库 | SQLite 单文件 `data/notebook.db` | 只能**单实例**跑；数据必须放**持久卷**；不能水平扩容 |
| 上传文件 | `data/files/**` 落本地磁盘 | 同上，且不能放对象存储直接当本地路径用 |
| 进程 | API(8000) + MCP(8765) 两个进程 | 两个容器（或两个 systemd 服务），MCP 通过 HTTP 调 API |
| 密钥 | `.env` 里的 LLM Key | 运行时注入，**不能打进镜像** |

这三条决定了：**任何需要多副本、弹性伸缩、无状态容器的方案，对本项目都不成立**（除非先把 SQLite 换成 Postgres、文件换成对象存储）。

## 二、部署层级：Docker 到底在哪一级

从「手动」到「平台化」，后端部署大致是这么一条阶梯：

| 级别 | 形态 | 典型做法 | 本项目适配度 |
| --- | --- | --- | --- |
| L0 | 本机/内网直跑 | `uvicorn app.main:app`，`dev.bat` | 现在就是 |
| L1 | 裸机 + 进程管理 | 云主机装 Python/venv，systemd 托管，Nginx 反代 + certbot | 可行，手工步骤多 |
| L2 | PaaS 托管运行时 | 推代码，平台用 buildpack 构建：Render / Railway / Fly.io / Zeabur / 阿里云 SAE / 腾讯云 CloudBase 云托管 | **最省事**，但要确认有持久磁盘 |
| L3 | 单机容器编排 | 一台云主机 + `docker compose up -d` + Caddy/Nginx | **最匹配**，可控、可迁移 |
| L4 | 托管容器 / Serverless 容器 | 推镜像到 ACR/TCR，平台调度：ECS Fargate、Cloud Run、ACK Serverless、TKE Serverless | 可用，但持久卷要单独配，且天然倾向多副本 |
| L5 | Kubernetes | 自建/托管 K8s + Helm + Ingress | 对单机 SQLite 应用属于过度设计 |

**结论：Docker 本身不是「一种部署方式」，它是 L3 的默认实现，同时是 L4 的准入格式。**

- 在 L3，Docker 提供的是「打包 + 隔离 + 一条命令起停」；
- 在 L4，Docker 提供的是「交付物格式」（OCI 镜像），调度交给平台；
- 在 L2，Docker 可有可无——平台帮你构建，你只管推代码；很多 PaaS 也支持用你的 Dockerfile 构建，那相当于「借 L2 的运维，用 L3 的打包」。

一句话记忆：**L1 靠文档，L2 靠平台，L3 靠 Docker，L4 靠镜像，L5 靠编排。**

## 三、三条可选路线

### 路线 A：PaaS 直推（最快，半天上线）

适合「只想让它有个公网地址」。选支持**持久磁盘**的平台（Fly.io volume、Render Persistent Disk、Zeabur 挂载卷）。

```bash
# 以支持 Dockerfile 的 PaaS 为例，基本就是：
# 1. 仓库连上去，构建方式选 Dockerfile
# 2. 挂一个持久卷到 /app/data
# 3. 配环境变量 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
# 4. 实例数固定为 1，关掉自动扩缩
```

坑：免费档通常**没有持久磁盘**，容器一重启 SQLite 就回滚成空库。

### 路线 B：云主机 + Docker Compose（推荐，也是本文重点）

一台 2C2G 的轻量服务器就够。Docker 负责打包和进程隔离，Caddy 负责 HTTPS，数据落在 Docker 命名卷里。

### 路线 C：托管容器（想练云原生时再上）

镜像推到阿里云 ACR / 腾讯云 TCR，用 ACK Serverless 或 TKE Serverless 跑。**必须**把持久卷挂到 `/app/data`，并把副本数锁死为 1；否则两个 Pod 各写各的 SQLite，直接锁冲突。

## 四、Docker 实操

仓库里已经准备好三个文件：

- `Dockerfile`：两阶段构建，非 root 运行，带 HEALTHCHECK
- `.dockerignore`：排除 `.venv`、`data/`、`.env`、`.git`
- `docker-compose.yml`：`api` + `mcp` 两个服务，共用命名卷 `notebook-data`

### 1. 构建镜像

```bash
docker build -t notebook:latest .
docker images | grep notebook      # 看体积，正常在 250MB 上下
```

想验证「层缓存」：改一行 `app/main.py` 再 build，依赖那几层应该全是 `CACHED`。

### 2. 单容器跑（理解最小单元）

```bash
docker run -d --name notebook \
  -p 8000:8000 \
  -v notebook-data:/app/data \
  --env-file .env \
  notebook:latest

docker logs -f notebook            # 看 uvicorn 启动日志
docker exec -it notebook sh        # 进容器，验证 /app/data/notebook.db 存在
```

访问 http://localhost:8000 。此时 `docker rm -f notebook` 再重跑，数据还在——因为数据在卷里，不在容器里。**这就是容器「无状态」的含义：容器可丢弃，状态在卷/外部服务。**

### 3. Compose 起全套（推荐）

```bash
cp .env.example .env               # 首次，填真实 Key
docker compose up -d --build       # 构建并后台启动
docker compose ps                  # 看状态，api 应为 healthy
docker compose logs -f api
docker compose down                # 停止并删容器，卷保留
docker compose down -v             # 连卷一起删 —— 数据全没，慎用
```

两个服务的通信：`mcp` 里配 `NOTEBOOK_API_URL=http://api:8000`，靠 Compose 自建网络的服务名解析，**不能写 127.0.0.1**（那是容器自己）。

### 4. 数据备份与恢复

```bash
# 备份（不用停服务；更严谨的做法是先 sqlite3 .backup）
docker compose cp api:/app/data/notebook.db ./backup-$(date +%F).db

# 整个 data 目录打包
docker run --rm -v notebook-data:/data -v "$PWD:/backup" alpine \
  tar czf /backup/data-$(date +%F).tar.gz -C /data .

# 恢复
docker compose down
docker run --rm -v notebook-data:/data -v "$PWD:/backup" alpine \
  sh -c "rm -rf /data/* && tar xzf /backup/data-2026-12-07.tar.gz -C /data"
docker compose up -d
```

### 5. 更新与回滚

```bash
git pull
docker compose up -d --build       # 重建 api，mcp 复用同一镜像
```

回滚靠**镜像 tag**，别只用 `latest`：

```bash
docker build -t notebook:2026-12-07 .
# compose 里 image 改成 notebook:2026-12-07，或
docker tag notebook:2026-12-07 notebook:latest && docker compose up -d
```

### 6. 加 HTTPS（Caddy，两行）

云主机安全组只开 80/443，`api` 端口改成 `127.0.0.1:8000:8000`，再起一个 Caddy：

```caddyfile
notebook.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy 会自动申请并续期证书；用 Nginx 的话配 `proxy_pass http://127.0.0.1:8000` + certbot 即可。反向代理还要放开上传体积（`client_max_body_size 50m`），否则导入 PDF/截图会 413。

## 五、上线检查清单

- [ ] `data/` 挂的是卷，不是容器内路径
- [ ] 副本数 = 1，没有开自动扩缩
- [ ] `.env` 没进镜像：`docker run --rm notebook:latest ls -a /app` 应看不到 `.env`
- [ ] 容器以非 root 运行：`docker exec notebook id` 不是 uid=0
- [ ] 生产没带 `--reload`
- [ ] 时区正确：`docker exec notebook date`
- [ ] 只有 80/443 对公网开放；8765 只绑回环
- [ ] 有定时备份，且**实际恢复演练过一次**
- [ ] 日志走 stdout，用 `docker logs` 或 journald 收集，不写容器内文件

## 六、这个项目最容易踩的坑

1. **bind mount 权限**：`-v ./data:/app/data` 在 Linux 上会把宿主机目录的 uid 带进容器，非 root 的 `app` 用户写不进去 → `Permission denied`。用命名卷（本文做法），或宿主机 `chown -R 1000:1000 data`。
2. **SQLite 放网络盘**：NFS / SMB / 对象存储挂载会让文件锁失效，轻则 `database is locked`，重则库损坏。必须本地块存储。
3. **多副本写同一个库**：容器编排默认想起 2 个副本做高可用，对 SQLite 是灾难。锁死 1 副本。
4. **`COPY . .`**：会把 `.env`、3MB 的 `notebook.db`、`.venv` 全烤进镜像，镜像臃肿还泄密。本项目的 Dockerfile 是显式 COPY 目录 + `.dockerignore` 双保险。
5. **忘了挂卷**：`docker compose down` 后再 up，数据回到初始状态——这是新手最常见的数据丢失原因。
6. **容器内写 127.0.0.1**：容器里的 `127.0.0.1` 是容器自己，不是宿主机，也不是隔壁容器。
7. **`latest` 一把梭**：出问题无法回滚到上一个可用版本。
8. **时区 UTC**：不设 `TZ`，页面上的时间会比北京时间少 8 小时。

## 七、Docker 复习要点对照

| 概念 | 在本项目里的落点 |
| --- | --- |
| 镜像 / 容器 / 卷 | 镜像是模板，容器是实例，卷存 `notebook.db` |
| 分层与缓存 | `COPY requirements.txt` 单独一层，改代码不重装依赖 |
| 多阶段构建 | builder 装依赖 → runtime 只拷 venv |
| 构建上下文 | `.dockerignore` 决定哪些文件发给 daemon |
| 端口映射 | `-p 8000:8000` = 宿主机:容器 |
| 容器网络 | Compose 内用服务名 `api:8000` 互访 |
| 数据持久化 | 命名卷 `notebook-data` |
| 健康检查 | `HEALTHCHECK` + `depends_on: condition: service_healthy` |
| 环境变量 | `env_file` 注入，镜像内不留密钥 |
| 进程管理 | 一个容器一个前台进程，`restart: unless-stopped` |
