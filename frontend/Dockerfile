# ---------- 构建阶段 ----------
FROM node:20-alpine AS build

WORKDIR /app

COPY package.json ./
RUN npm ci --no-audit --no-fund --loglevel=error

COPY . .
ARG VITE_API_BASE=/api
ENV VITE_API_BASE=$VITE_API_BASE
RUN npm run build

# ---------- 运行阶段 ----------
FROM nginx:1.27-alpine

RUN mkdir -p /etc/nginx/snippets
COPY nginx/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY nginx/docs-headers.conf /etc/nginx/snippets/docs-headers.conf
COPY nginx/locations.conf /etc/nginx/snippets/locations.conf
COPY nginx/server-common.conf /etc/nginx/snippets/server-common.conf
COPY nginx/nginx-ssl.conf /etc/nginx/nginx-ssl.conf
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1/ || exit 1
