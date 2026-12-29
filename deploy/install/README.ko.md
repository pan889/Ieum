# 한 노드에 깔기

[English](README.md) · **한국어**

한 줄이면 선다. Docker 와 Compose(v2)만 있으면 된다.

```bash
curl -fsSLO https://raw.githubusercontent.com/pan889/Ieum/v1.2.2/deploy/install/install.sh
sh install.sh --url https://ieum.example.com
```

> 남이 준 스크립트를 그냥 파이프로 넘기지 말고 **한 번 열어 보는 쪽**을 권한다.
> 600줄쯤이고 하는 일이 다 적혀 있다. 저장소를 받아 뒀다면
> `deploy/install/install.sh` 를 그대로 쓰면 된다 — 같은 판을 깔 때는 옆의
> `compose.yml` 을 알아서 집는다.

물어보는 것은 **주소 하나**다. 나머지(비밀 키·DB 비밀번호·스토리지 열쇠)는
그 자리에서 만들어 `.env` 에 넣는다.

중간에 멈췄으면(이미지를 못 당겼을 때 등) 고친 뒤 **같은 명령을 다시 친다.** 이어서
하고, 끝나면 관리자 계정을 찍어 준다. 비밀은 다시 만들지 않는다.

## 무엇이 서는가

| | |
|---|---|
| `web` | 화면. **밖으로 나가는 포트는 이것 하나뿐이다** |
| `api`·`worker` | 앱과 배경 작업 |
| `postgres` | PGroonga 가 든 이미지 (한국어 검색이 이 위에 선다) |
| `redis` | 큐와 캐시 |
| `minio` | 첨부 저장소 |
| `migrate`·`seed`·`minio-init` | 한 번 돌고 끝나는 것들 |

포트가 하나인 이유: 앞에 TLS 를 세울 때 **붙일 곳이 한 군데**여야 하기
때문이다. 첨부도 같은 오리진으로 나간다 — `web` 의 nginx 가 버킷 경로
(`/ieum-attachments/`)를 스토리지로 그대로 넘긴다. 경로를 고치지 않는 것이
중요하다: presigned 서명에 경로와 Host 가 들어 있어서 한 글자만 달라져도
스토리지가 403 을 낸다.

## 앞에 프록시를 세울 때

```
https://ieum.example.com  →  127.0.0.1:8080
```

https 주소로 깔면 8080 은 **이 기계에만** 열린다(`.env` 의
`IEUM_HTTP_BIND=127.0.0.1`). 밖으로 열려 있으면 프록시를 건너뛰고 들어와 접속자 IP
를 꾸밀 수 있다. **프록시가 다른 기계나 컨테이너에 있으면** `--bind 0.0.0.0` 으로
깔고(이미 깔았으면 `.env` 를 고친 뒤 `docker compose up -d`), 그 포트는 방화벽으로
프록시만 붙게 한다. 판을 올릴 때는 이 값을 바꾸지 않고, 열려 있으면 경고만 한다.

`IEUM_PUBLIC_URL` 은 **사람이 치는 주소**(`https://…`)여야 한다 — 이 값이
쿠키·첨부 링크·메일 링크에 그대로 들어간다.

`IEUM_TRUSTED_PROXY_HOPS` 는 접속자 IP 를 읽을 때 믿는 프록시 수다. 이 설치본의
nginx 가 하나, 앞의 프록시가 하나다 — **프록시가 없으면 1, 하나면 2.** 설치
스크립트가 주소를 보고 정해 `.env` 에 적는다: https 이거나, http 인데 주소의 포트와
여는 포트가 다르면(`http://ieum.corp` → 8080) 2, 아니면 1 이다. 프록시 구성이 이와
다르면 `.env` 에서 고친다. **틀리면 로그인 제한이 깨진다** — 크면 접속자가 IP 를
꾸며 제한을 피하고, 작으면 모두가 프록시 주소 하나로 보여 몇 번의 실패로 전원이
막힌다.

1.2.1 이하로 깐 `.env` 에는 이 줄이 없다. 판을 올리면 스크립트가 적어 넣고 무엇을
적었는지 말한다. 줄이 없는 채로는 `docker compose` 가 뜨기 전에 멈추고, 그때는
`./install.sh` 를 한 번 더 치면 된다.

## 판 올리기

```bash
sh install.sh --version 1.2.2
```

비밀은 다시 만들지 않는다. `compose.yml` 은 **그 판의 것으로 갈아 끼운다** —
이미지만 새것이 되고 설정이 옛것으로 남으면 몇 달 뒤 엉뚱한 증상이 된다.
그래서 **`compose.yml` 은 우리 것**이다. 고칠 것이 있으면 옆에
`compose.override.yml` 을 두면 compose 가 겹쳐 읽고, 설치 스크립트는 그
파일을 건드리지 않는다.

설치 자리에서 치면 `compose.yml` 과 `install.sh` 를 **그 판의 태그에서 받아**
갈아 끼운다(`raw.githubusercontent.com/…/v<판>/deploy/install/`). 그래서 그
주소로 나갈 수 있어야 한다. 그것이나 이미지를 받지 못하면 `.env` 의 판과
`compose.yml` 을 그대로 두고 멈춘다 — 한쪽만 새것인 어중간한 상태를 남기지 않는다.

> 1.2.1 까지의 `install.sh` 는 설치 자리에서 친 판올림에서 `compose.yml` 을 안
> 바꿨다("이미 이 자리에 있다"). 그 스크립트로는 몇 번을 쳐도 안 바뀌므로,
> **올릴 판의 `install.sh` 를 먼저 받아서** 친다:
>
> ```bash
> cd <설치한 자리>
> curl -fsSLO https://raw.githubusercontent.com/pan889/Ieum/v<판>/deploy/install/install.sh
> sh install.sh --version <판>
> ```

## 백업할 것

| | |
|---|---|
| `.env` | **`IEUM_SECRET_KEY` 가 여기 있다.** 잃으면 MFA·웹훅 시크릿을 못 되살린다 |
| `ieum_pgdata` 볼륨 | 데이터 전부 |
| `ieum_miniodata` 볼륨 | 첨부 파일 |

뜨고 되돌리는 명령은 [설명서의 백업 안내](https://pan889.github.io/Ieum/operations/#4)에
있다.

`docker compose down` 은 볼륨을 지우지 않는다. `down -v` 는 **지운다.**

## 같은 기계에서 소스도 돌린다면

compose 프로젝트 이름이 둘 다 `ieum` 이다. 그러면 저장소에서 친
`docker compose` 가 **이 설치본의 컨테이너를 자기 것으로 알고 치운다.**
한 기계에서 둘 다 굴리려면 한쪽에 다른 이름을 준다:

```bash
COMPOSE_PROJECT_NAME=ieum-dev docker compose up -d   # 저장소 쪽에서
```

## 안 하는 것

- **이미지를 빌드하지 않는다.** 판을 붙여 낸 것을 레지스트리에서 당긴다 —
  그래야 깐 사람과 우리가 같은 바이트를 돈다. 소스에서 빌드해 돌리려면
  저장소 루트의 `docker-compose.yml` 과 `deploy/compose/prod.yml` 을 쓴다.
- **TLS 를 대신 끝내 주지 않는다.** 인증서는 배포마다 다르다(사내 CA,
  Let's Encrypt, 로드밸런서). 앞에 이미 있는 것을 쓰는 편이 낫다.
- **메일 서버를 세우지 않는다.** `.env` 의 `IEUM_SMTP_*` 를 채운다.
  비워 두면 앱은 뜨지만 초대·알림 메일이 안 나간다.
- **여러 대로 못 늘린다.** 이 파일은 한 노드짜리다. 여러 대는 Helm 차트
  (`deploy/helm/`)와 [설명서의 HA 안내](https://pan889.github.io/Ieum/operations/#6-ha)를 본다.
