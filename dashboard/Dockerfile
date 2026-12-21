# Build the React app, then run only the zero-dependency Node server + static files.
# The build stage makes platform-independent JS/CSS, so it always runs natively:
# npm under QEMU arm64 emulation crashes ("Illegal instruction").
FROM --platform=$BUILDPLATFORM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tsconfig.json vite.config.ts index.html ./
COPY src ./src
RUN npm run build

FROM node:22-alpine
ENV NODE_ENV=production PORT=3001 STATIC_DIR=/app/dist
WORKDIR /app
COPY server ./server
COPY --from=build /app/dist ./dist
RUN rm -f server/*.test.mjs
USER node
EXPOSE 3001
HEALTHCHECK --interval=15s --timeout=3s CMD wget -qO- http://127.0.0.1:3001/healthz || exit 1
CMD ["node", "server/index.mjs"]
