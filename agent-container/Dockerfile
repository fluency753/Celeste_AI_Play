# 智能体容器：固定版本的 Claude Code / Codex + 离线科学计算环境 + 出站防火墙 + 托管配置。
# 智能体以普通用户 agent 运行；防火墙与托管配置归 root 所有，智能体无权修改。

# .NET SDK 压缩包单独放在一个只用来下载的阶段里，主镜像构建时临时挂进来解压，压缩包本身不进镜像的任何一层。
# --checksum 是微软官方包的 SHA-256：内容固定，重建镜像时走缓存、不再重下。
ARG DOTNET_SDK_VERSION=8.0.426
FROM scratch AS dotnet-sdk
ARG DOTNET_SDK_VERSION
ADD --checksum=sha256:bb691c98abc8797eedbd48d3a766bc734214aed746e52e2691d8bbb268c60764 \
    https://builds.dotnet.microsoft.com/dotnet/Sdk/${DOTNET_SDK_VERSION}/dotnet-sdk-${DOTNET_SDK_VERSION}-linux-x64.tar.gz /dotnet-sdk.tar.gz

FROM node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=2.1.354
ARG SANDBOX_RUNTIME_VERSION=0.0.81
ARG CODEX_VERSION=0.169.0
LABEL org.celeste-ai-play.codex-version=${CODEX_VERSION}

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates iptables iproute2 dnsutils procps less jq git \
        bubblewrap socat \
        python3 python3-venv python3-dev build-essential \
    && rm -rf /var/lib/apt/lists/*

# 离线科学计算库：智能体运行时没有网络，只能用这里预装的
RUN python3 -m venv /opt/py \
    && /opt/py/bin/pip install --no-cache-dir \
        numpy==2.2.6 scipy==1.15.3 numba==0.61.2 pillow==11.2.1 networkx==3.4.2
ENV PATH=/opt/py/bin:$PATH

RUN npm install -g --fetch-timeout=900000 @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} @anthropic-ai/sandbox-runtime@${SANDBOX_RUNTIME_VERSION} \
    && claude --version \
    && npm cache clean --force

# 与宿主协议版本固定一致；模型客户端及原生编程工具直接在隔离容器运行。
RUN npm install -g @openai/codex@${CODEX_VERSION} \
    && codex --version \
    && npm cache clean --force

# celeste_read renders bounded PDF pages through the same Poppler utilities as Read.
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils \
    && rm -rf /var/lib/apt/lists/*

# 显卡计算（只对本机设置开了显卡的智能体有用，见 docs/DEPLOY.md「容器显卡」）：NVIDIA 官方 Debian 12 软件源的
# CUDA 13.5 编译器 nvcc 与运行库（依赖带上 CCCL，即 Thrust/CUB 头文件），下载约 90 MB；不装驱动，驱动在宿主机，
# 由 docker run --gpus all 直通（WSL2 下是 /dev/dxg 与 libcuda）。13.5 支持 RTX 50 系（sm_120），宿主驱动要支持 CUDA 13.5。
ADD https://developer.download.nvidia.com/compute/cuda/repos/debian12/x86_64/cuda-keyring_1.1-1_all.deb /tmp/cuda-keyring.deb
RUN dpkg -i /tmp/cuda-keyring.deb && rm /tmp/cuda-keyring.deb \
    && apt-get update && apt-get install -y --no-install-recommends cuda-nvcc-13-5 cuda-cudart-dev-13-5 \
    && rm -rf /var/lib/apt/lists/* \
    && /usr/local/cuda-13.5/bin/nvcc --version
ENV PATH=/usr/local/cuda-13.5/bin:$PATH

# .NET 8 SDK：让不设限制的智能体（例如拿到模拟器源码的 TAS 优化系列）自己改、自己编 C# 程序。微软官方 Linux x64 压缩包
# （构建时下载约 207 MB，见文件开头的 dotnet-sdk 阶段），再按官方发布元数据的 SHA-512 校验，解压约 580 MB。
# 容器运行时没有网络：只能编不依赖 NuGet 包的项目，也不能做 self-contained 发布。
ARG DOTNET_SDK_SHA512=8141d01bdc53f604aed3bb661b604707a64209f8a947cd81bf95b4f518951593d77864069191f54ea5e84362a409da6b0f69074bf893b283d7e0cf93e2bf20a8
RUN --mount=type=bind,from=dotnet-sdk,source=/dotnet-sdk.tar.gz,target=/tmp/dotnet-sdk.tar.gz \
    echo "${DOTNET_SDK_SHA512}  /tmp/dotnet-sdk.tar.gz" | sha512sum -c - \
    && mkdir -p /opt/dotnet && tar -xzf /tmp/dotnet-sdk.tar.gz -C /opt/dotnet \
    && chmod -R a+rX /opt/dotnet && ln -s /opt/dotnet/dotnet /usr/local/bin/dotnet \
    && DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 dotnet --list-sdks
ENV DOTNET_ROOT=/opt/dotnet DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1

# 托管配置（最高优先级，归 root 所有）
RUN mkdir -p /etc/claude-code
RUN mkdir -p /etc/codex
COPY managed-settings.json /etc/claude-code/managed-settings.json
COPY codex-requirements.toml /etc/codex/requirements.toml
COPY codex-tool-hook.py /usr/local/lib/celeste/codex-tool-hook.py
COPY codex-shell.py /usr/local/lib/celeste/codex-shell.py
COPY codex-app-server.py /usr/local/lib/celeste/codex-app-server.py
COPY program_sandbox.py /usr/local/lib/celeste/program_sandbox.py
COPY gpu_settings.py /usr/local/lib/celeste/gpu_settings.py
COPY init-firewall.sh /usr/local/sbin/init-firewall.sh
COPY entrypoint.sh /usr/local/sbin/entrypoint.sh
COPY netcheck.py /opt/netcheck.py
COPY celeste-gate.py /usr/local/lib/celeste/gate.py
COPY celeste-stop.py /usr/local/lib/celeste/stop.py
RUN chmod 644 /etc/claude-code/managed-settings.json /usr/local/lib/celeste/gate.py \
    /etc/codex/requirements.toml /usr/local/lib/celeste/codex-tool-hook.py /usr/local/lib/celeste/codex-shell.py \
    /usr/local/lib/celeste/codex-app-server.py \
    /usr/local/lib/celeste/program_sandbox.py /usr/local/lib/celeste/gpu_settings.py \
    && chmod 755 /usr/local/sbin/init-firewall.sh /usr/local/sbin/entrypoint.sh

# 普通用户：工作区 /workspace（可写，挂载宿主目录），知识库 /kb（只读挂载）
RUN useradd -m -s /bin/bash -u 1500 agent \
    && mkdir -p /workspace /kb /home/agent/.claude /home/agent/.codex /var/lib/celeste-codex-login \
    && chmod 700 /var/lib/celeste-codex-login \
    && chown agent:agent /workspace /home/agent/.claude /home/agent/.codex /var/lib/celeste-codex-login

# Windows bind mounts can report nobody/root ownership. Trust only the explicit
# workspace, in root-owned system config; never disable ownership checks globally.
RUN git config --system --add safe.directory /workspace \
    && mkdir -p /usr/local/share/celeste-git-template \
    && git config --system init.templateDir /usr/local/share/celeste-git-template
# git init uses an empty template (no sample hooks); workspace repositories never need hooks.

ENV CLAUDE_CONFIG_DIR=/home/agent/.claude \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    ENABLE_CLAUDEAI_MCP_SERVERS=false \
    CLAUDE_CODE_DISABLE_CLAUDE_MDS=1 \
    CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

WORKDIR /workspace
ENTRYPOINT ["/usr/local/sbin/entrypoint.sh"]
