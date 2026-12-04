# 智能体容器：固定版本的 Claude Code / Codex + 离线科学计算环境 + 出站防火墙 + 托管配置。
# 智能体以普通用户 agent 运行；防火墙与托管配置归 root 所有，智能体无权修改。
FROM node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=2.1.309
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
# CUDA 13.5 编译器 nvcc 与运行库（依赖带上 CCCL，即 Thrust/CUB 头文件），约 40～60 MB；不装驱动，驱动在宿主机，
# 由 docker run --gpus all 直通（WSL2 下是 /dev/dxg 与 libcuda）。13.5 支持 RTX 50 系（sm_120），宿主驱动要支持 CUDA 13.5。
ADD https://developer.download.nvidia.com/compute/cuda/repos/debian12/x86_64/cuda-keyring_1.1-1_all.deb /tmp/cuda-keyring.deb
RUN dpkg -i /tmp/cuda-keyring.deb && rm /tmp/cuda-keyring.deb \
    && apt-get update && apt-get install -y --no-install-recommends cuda-nvcc-13-5 cuda-cudart-dev-13-5 \
    && rm -rf /var/lib/apt/lists/* \
    && /usr/local/cuda-13.5/bin/nvcc --version
ENV PATH=/usr/local/cuda-13.5/bin:$PATH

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
