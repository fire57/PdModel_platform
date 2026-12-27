FROM node:22-alpine AS build
WORKDIR /site
COPY frontend/index.html frontend/style.css frontend/app.js ./
COPY examples/sample_request.json ./example.json
RUN node --check app.js

FROM alpine:3.24
RUN apk add --no-cache 'nginx>=1.30.7-r0'
COPY frontend/nginx-main.conf /etc/nginx/nginx.conf
COPY frontend/nginx.conf /etc/nginx/scoring.conf
COPY --from=build /site/ /usr/share/nginx/html/
USER 101:101
EXPOSE 8080
STOPSIGNAL SIGQUIT
CMD ["nginx","-e","stderr","-g","daemon off;"]
