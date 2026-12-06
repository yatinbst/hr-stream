FROM node:20-slim
WORKDIR /app
ENV NODE_ENV=production
COPY package*.json ./
RUN npm ci --omit=dev
COPY src ./src
# DATA_DIR is NOT hardcoded: set it in the platform, or on Railway it is picked up from the attached
# Volume (RAILWAY_VOLUME_MOUNT_PATH). We run as root because Railway Volumes are mounted root-owned;
# a non-root user could not write the login session there and it would be lost on every redeploy.
RUN mkdir -p /data
EXPOSE 8080
CMD ["node", "src/index.js"]
