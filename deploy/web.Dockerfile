# 前端：node 构建静态产物，nginx 托管并反代 /api（含 SSE）。
FROM node:22-alpine AS build

WORKDIR /app
COPY campus-portal/web/package.json campus-portal/web/package-lock.json ./
RUN npm ci
COPY campus-portal/web/ ./
RUN npm run build

FROM nginx:1.27-alpine

# OCI 标签：发布流水线通过 build-arg 注入版本与提交号（本地构建可用默认值）
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="campus-portal-web" \
      org.opencontainers.image.description="校园知识库前端：nginx 托管静态产物并反代 /api" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.source="https://github.com/joker0319/campus-kb"

# htpasswd 由启动脚本按环境变量生成；nginx 不内置 apache2-utils
RUN apk add --no-cache apache2-utils

COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY deploy/api_proxy.conf /etc/nginx/api_proxy.conf
# 生产 TLS 模板：entrypoint 按证书状态二选一渲染到 default.conf
COPY deploy/nginx-locations.conf /etc/nginx/locations.conf
COPY deploy/nginx-bootstrap.conf /etc/nginx/nginx-bootstrap.template
COPY deploy/nginx-tls.conf /etc/nginx/nginx-tls.template
COPY deploy/entrypoint.sh /docker-entrypoint.d/20-campus-auth.sh
RUN chmod +x /docker-entrypoint.d/20-campus-auth.sh

COPY --from=build /app/dist/ /usr/share/nginx/html/

EXPOSE 80
