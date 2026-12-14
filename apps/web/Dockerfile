FROM node:22-alpine AS base
RUN apk upgrade --no-cache
WORKDIR /workspace

FROM base AS dependencies
RUN npm install --global npm@12.2.3
COPY package.json package-lock.json ./
RUN npm ci

FROM base
RUN rm -r /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx
COPY --from=dependencies /workspace/node_modules ./node_modules
COPY . .
CMD ["node", "node_modules/next/dist/bin/next", "dev", "--port", "3000", "--hostname", "0.0.0.0"]
