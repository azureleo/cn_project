# 채팅 프로토콜 3

TCP 또는 TLS 연결 위에서 한 패킷을 한 줄(`\n`)로 보내며 필드는 탭(`\t`)으로 구분한다.
텍스트는 NFC 정규화 UTF-8을 Base64로, 이미지는 원본 PNG/GIF 바이트를 Base64로 인코딩한다.
서버 시각은 UTC ISO 8601이고 클라이언트가 표시 시간대로 변환한다.

## 최초 인증: 클라이언트 → 서버

연결마다 다음 중 하나를 첫 패킷으로 보낸다.

| 패킷 | 의미 |
|---|---|
| `HELLO name_b64 avatar_b64 [status_b64]` | 저장되지 않는 게스트 접속 |
| `AUTH_LOGIN username_b64 password_b64` | SQLite 계정 로그인 |
| `AUTH_REGISTER username_b64 password_b64 display_name_b64 avatar_b64` | 새 계정 가입 및 로그인 |

성공하면 서버는 `WELCOME user_id 3 identity`를 보낸다. `identity`는 `guest` 또는
`account`다. 비밀번호 필드는 Base64로 패킷 경계를 보호할 뿐 암호화가 아니므로, 네트워크
노출을 막으려면 TLS를 사용해야 한다.

## 일반 클라이언트 → 서버

| 패킷 | 의미 |
|---|---|
| `CHAT request_id kind payload_b64` | 현재 방에 유형별 메시지 전송 |
| `PROFILE name_b64 avatar_b64 status_b64` | 프로필 변경. 계정이면 DB에도 저장 |
| `ROOM_LIST` | 최신 방 목록 요청 |
| `ROOM_CREATE name_b64 image_b64 password_b64` | 방 생성 후 자동 입장 |
| `ROOM_JOIN room_id password_b64` | 방 입장 |
| `ROOM_LEAVE` | 기본 방(ID 1)으로 이동 |
| `ROOM_UPDATE room_id name_b64 image_b64` | 방장 정보 변경 |
| `PING` / `QUIT` | 연결 확인 / 정상 종료 |

`kind`와 `payload_b64`의 의미는 다음과 같다.

| kind | payload |
|---|---|
| `text` | UTF-8 텍스트 Base64 |
| `image` | PNG/GIF 원본 바이트 Base64 |
| `sticker` | 이모지 텍스트 Base64 |
| `weather` | UTF-8 JSON 날씨 카드 Base64 |

버전 2의 `CHAT request_id text_b64`와 초기 `CHAT text_b64`도 텍스트로 받아들인다.

## 서버 → 클라이언트

| 패킷 | 의미 |
|---|---|
| `WELCOME user_id 3 identity` | 사용자 ID, 프로토콜 버전, 접속 유형 |
| `ROOM_LIST_BEGIN count` / `ROOM_LIST_END` | 방 목록 스냅샷 경계 |
| `ROOM_INFO id name_b64 image_b64 owner_id locked member_count` | 방 목록 항목/변경 |
| `ROOM_CREATED room_id` | 방 생성 완료 |
| `ROOM_RESET room_id` | 현재 화면을 비우고 새 방 스냅샷 시작 |
| `ROOM_STATE id name_b64 image_b64 owner_id` | 현재 방 정보/소유권 변경 |
| `USER_JOIN id name_b64 avatar_b64 status_b64` | 현재 방 사용자/입장 |
| `USER_UPDATE id name_b64 avatar_b64 status_b64` | 프로필 변경 |
| `USER_LEAVE id` | 현재 방 퇴장 |
| `HISTORY_BEGIN room_id count` / `HISTORY_END room_id` | 최근 기록 경계 |
| `CHAT_MESSAGE message_id room_id sender_id name_b64 avatar_b64 UTC kind payload_b64` | 저장/실시간 메시지 |
| `CHAT_ACK request_id message_id UTC` | 서버 저장 및 ID 부여 완료 |
| `PONG` | `PING` 응답 |
| `ERROR code` | 형식·인증·권한·저장 오류 |

방 입장 순서는 일반적으로 `ROOM_RESET`, `ROOM_STATE`, `USER_JOIN`들,
`HISTORY_BEGIN`, 0개 이상의 `CHAT_MESSAGE`, `HISTORY_END`다.

## 오류 코드

| 코드 | 의미 |
|---|---|
| `HELLO_REQUIRED` | 최초 인증 전에 일반 명령을 보냄 |
| `AUTH_INVALID_REQUEST` | 가입/로그인 필드 형식 오류 |
| `AUTH_INVALID` | 아이디 또는 비밀번호 불일치 |
| `ACCOUNT_EXISTS` | 중복 계정 아이디 |
| `ACCOUNT_ALREADY_ONLINE` | 동일 계정이 이미 접속 중 |
| `PASSWORD_HASH_FAILED` / `AUTH_DATA_INVALID` | 인증 데이터 처리 실패 |
| `STORAGE_ERROR` | SQLite 처리 실패 |
| `INVALID_PROFILE` / `INVALID_MESSAGE` / `INVALID_ROOM` | 크기 또는 형식 오류 |
| `ROOM_NOT_FOUND` / `ROOM_PASSWORD_INVALID` | 방 또는 비밀번호 오류 |
| `ROOM_PERMISSION_DENIED` / `ROOM_LIMIT_REACHED` | 권한 또는 방 수 제한 |
| `PACKET_TOO_LARGE` / `UNKNOWN_COMMAND` | 패킷 제한 또는 미지원 명령 |

## 저장과 전송 보안

- SQLite는 계정·프로필·방과 방별 최대 1,000개 메시지를 저장한다.
- 계정 비밀번호는 무작위 16바이트 솔트와 PBKDF2-HMAC-SHA256 120,000회 결과를 저장한다.
- 입장 시 메모리/DB의 최근 메시지 100개만 전송한다.
- TLS 사용 여부는 패킷 형식이 아니라 서버 `--tls`와 클라이언트 `--tls` 옵션으로 결정한다.
- TLS 서버는 범용 `TLS_server_method()`를 사용하고 최소 TLS 1.2로 제한한다.
