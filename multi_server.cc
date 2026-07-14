// Multi-room Discord-style chat server.
// Build: make (requires libsqlite3-dev and libssl-dev)

#include "storage.hpp"

#include <openssl/err.h>
#include <openssl/ssl.h>

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <climits>
#include <cstdio>
#include <cerrno>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <iostream>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace {

constexpr std::size_t MAX_CLIENTS = 64;
constexpr std::uint64_t PROTOCOL_VERSION = 3;
constexpr std::size_t MAX_ROOMS = 64;
constexpr std::size_t MAX_HISTORY_PER_ROOM = 100;
constexpr std::size_t READ_BUFFER_SIZE = 8192;
constexpr std::size_t MAX_PACKET_SIZE = 2 * 1024 * 1024;
constexpr std::size_t MAX_NAME_BASE64 = 256;
constexpr std::size_t MAX_STATUS_BASE64 = 512;
constexpr std::size_t MAX_CHAT_BASE64 = 64 * 1024;
constexpr std::size_t MAX_IMAGE_BASE64 = 1024 * 1024;
constexpr std::size_t MAX_STICKER_BASE64 = 1024;
constexpr std::size_t MAX_WEATHER_BASE64 = 16 * 1024;
constexpr std::size_t MAX_PASSWORD_BASE64 = 256;
constexpr std::size_t MAX_REQUEST_ID = 128;

struct Client {
    Client(int socket_fd, std::uint64_t client_id, SSL* tls_session = nullptr)
        : socket(socket_fd), id(client_id), ssl(tls_session) {}

    int socket;
    std::uint64_t id;
    std::uint64_t account_id = 0;
    bool ready = false;
    std::uint64_t current_room_id = 1;
    std::string name_base64;
    std::string avatar_base64;
    std::string status_base64;
    SSL* ssl = nullptr;
    bool open = true;  // guarded by send_mutex
    std::mutex send_mutex;
};

struct Message {
    std::uint64_t id;
    std::uint64_t sender_id;
    std::string sender_name_base64;
    std::string sender_avatar_base64;
    std::string created_at;
    std::string kind;
    std::string payload_base64;
};

struct Room {
    std::uint64_t id;
    std::uint64_t owner_id;
    std::string name_base64;
    std::string image_base64;
    std::string password_base64;
    bool owner_persistent = false;
    std::deque<Message> history;
};

std::vector<std::shared_ptr<Client>> clients;
std::unordered_map<std::uint64_t, Room> rooms;
std::mutex state_mutex;
std::atomic<std::uint64_t> next_guest_id{1000000000000ULL};
Storage storage;
SSL_CTX* tls_context = nullptr;

void fatal(const char* message) {
    std::cerr << message << ": " << std::strerror(errno) << '\n';
    std::exit(EXIT_FAILURE);
}

bool configure_tls(const std::string& certificate_path,
                   const std::string& private_key_path) {
    tls_context = SSL_CTX_new(TLS_server_method());
    if (tls_context == nullptr) {
        ERR_print_errors_fp(stderr);
        return false;
    }
    SSL_CTX_set_min_proto_version(tls_context, TLS1_2_VERSION);
    if (SSL_CTX_use_certificate_chain_file(
            tls_context, certificate_path.c_str()) != 1 ||
        SSL_CTX_use_PrivateKey_file(
            tls_context, private_key_path.c_str(), SSL_FILETYPE_PEM) != 1 ||
        SSL_CTX_check_private_key(tls_context) != 1) {
        ERR_print_errors_fp(stderr);
        SSL_CTX_free(tls_context);
        tls_context = nullptr;
        return false;
    }
    return true;
}

std::vector<std::string> split_tabs(const std::string& line) {
    std::vector<std::string> fields;
    std::size_t start = 0;
    while (true) {
        const std::size_t tab = line.find('\t', start);
        if (tab == std::string::npos) {
            fields.push_back(line.substr(start));
            return fields;
        }
        fields.push_back(line.substr(start, tab - start));
        start = tab + 1;
    }
}

bool parse_id(const std::string& value, std::uint64_t& result) {
    if (value.empty()) {
        return false;
    }
    try {
        std::size_t used = 0;
        result = std::stoull(value, &used);
        return used == value.size() && result > 0;
    } catch (...) {
        return false;
    }
}

bool valid_base64(const std::string& value, bool allow_empty = true) {
    if (value.empty()) {
        return allow_empty;
    }
    if (value.size() % 4 != 0) {
        return false;
    }
    std::size_t padding = 0;
    if (!value.empty() && value.back() == '=') {
        padding = 1;
        if (value.size() > 1 && value[value.size() - 2] == '=') {
            padding = 2;
        }
    }
    for (std::size_t index = 0; index < value.size() - padding; ++index) {
        const char character = value[index];
        const bool valid = (character >= 'A' && character <= 'Z') ||
                           (character >= 'a' && character <= 'z') ||
                           (character >= '0' && character <= '9') ||
                           character == '+' || character == '/';
        if (!valid) {
            return false;
        }
    }
    for (std::size_t index = value.size() - padding; index < value.size(); ++index) {
        if (value[index] != '=') {
            return false;
        }
    }
    return true;
}

bool valid_request_id(const std::string& value) {
    if (value.empty() || value.size() > MAX_REQUEST_ID) {
        return false;
    }
    for (const char character : value) {
        const bool valid = (character >= 'A' && character <= 'Z') ||
                           (character >= 'a' && character <= 'z') ||
                           (character >= '0' && character <= '9') ||
                           character == '-' || character == '_';
        if (!valid) {
            return false;
        }
    }
    return true;
}

bool valid_message_payload(const std::string& kind, const std::string& payload) {
    if (!valid_base64(payload, false)) {
        return false;
    }
    if (kind == "text") {
        return payload.size() <= MAX_CHAT_BASE64;
    }
    if (kind == "image") {
        return payload.size() <= MAX_IMAGE_BASE64;
    }
    if (kind == "sticker") {
        return payload.size() <= MAX_STICKER_BASE64;
    }
    if (kind == "weather") {
        return payload.size() <= MAX_WEATHER_BASE64;
    }
    return false;
}

bool send_all_socket(int socket_fd, const char* data, std::size_t length) {
    while (length > 0) {
#ifdef MSG_NOSIGNAL
        const ssize_t sent = send(socket_fd, data, length, MSG_NOSIGNAL);
#else
        const ssize_t sent = send(socket_fd, data, length, 0);
#endif
        if (sent < 0 && errno == EINTR) {
            continue;
        }
        if (sent <= 0) {
            return false;
        }
        data += sent;
        length -= static_cast<std::size_t>(sent);
    }
    return true;
}

bool send_all_client(const std::shared_ptr<Client>& client, const char* data,
                     std::size_t length) {
    if (client->ssl == nullptr) {
        return send_all_socket(client->socket, data, length);
    }
    while (length > 0) {
        const int chunk = static_cast<int>(
            std::min<std::size_t>(length, static_cast<std::size_t>(INT_MAX)));
        const int sent = SSL_write(client->ssl, data, chunk);
        if (sent > 0) {
            data += sent;
            length -= static_cast<std::size_t>(sent);
            continue;
        }
        const int error = SSL_get_error(client->ssl, sent);
        if (error == SSL_ERROR_WANT_READ || error == SSL_ERROR_WANT_WRITE) {
            continue;
        }
        return false;
    }
    return true;
}

ssize_t receive_some(const std::shared_ptr<Client>& client, char* buffer,
                     std::size_t size) {
    if (client->ssl == nullptr) {
        return recv(client->socket, buffer, size, 0);
    }
    while (true) {
        const int chunk = static_cast<int>(
            std::min<std::size_t>(size, static_cast<std::size_t>(INT_MAX)));
        const int received = SSL_read(client->ssl, buffer, chunk);
        if (received > 0) {
            return received;
        }
        const int error = SSL_get_error(client->ssl, received);
        if (error == SSL_ERROR_WANT_READ || error == SSL_ERROR_WANT_WRITE) {
            continue;
        }
        return 0;
    }
}

bool send_packet(const std::shared_ptr<Client>& client, const std::string& packet) {
    std::lock_guard<std::mutex> lock(client->send_mutex);
    if (!client->open) {
        return false;
    }
    const std::string line = packet + "\n";
    return send_all_client(client, line.data(), line.size());
}

std::vector<std::shared_ptr<Client>> ready_clients() {
    std::lock_guard<std::mutex> lock(state_mutex);
    std::vector<std::shared_ptr<Client>> result;
    for (const auto& client : clients) {
        if (client->ready) {
            result.push_back(client);
        }
    }
    return result;
}

std::vector<std::shared_ptr<Client>> room_clients(std::uint64_t room_id) {
    std::lock_guard<std::mutex> lock(state_mutex);
    std::vector<std::shared_ptr<Client>> result;
    for (const auto& client : clients) {
        if (client->ready && client->current_room_id == room_id) {
            result.push_back(client);
        }
    }
    return result;
}

void broadcast_all(const std::string& packet, std::uint64_t excluded_id = 0) {
    for (const auto& client : ready_clients()) {
        if (client->id != excluded_id) {
            send_packet(client, packet);
        }
    }
}

void broadcast_room(std::uint64_t room_id, const std::string& packet,
                    std::uint64_t excluded_id = 0) {
    for (const auto& client : room_clients(room_id)) {
        if (client->id != excluded_id) {
            send_packet(client, packet);
        }
    }
}

std::string utc_timestamp() {
    const std::time_t now = std::time(nullptr);
    std::tm value{};
    gmtime_r(&now, &value);
    char output[32];
    std::strftime(output, sizeof(output), "%Y-%m-%dT%H:%M:%SZ", &value);
    return output;
}

void send_error(const std::shared_ptr<Client>& client, const std::string& code) {
    send_packet(client, "ERROR\t" + code);
}

std::size_t room_member_count_locked(std::uint64_t room_id) {
    std::size_t count = 0;
    for (const auto& client : clients) {
        if (client->ready && client->current_room_id == room_id) {
            ++count;
        }
    }
    return count;
}

std::string room_info_packet_locked(const Room& room) {
    return "ROOM_INFO\t" + std::to_string(room.id) + "\t" + room.name_base64 +
           "\t" + room.image_base64 + "\t" + std::to_string(room.owner_id) +
           "\t" + (room.password_base64.empty() ? "0" : "1") + "\t" +
           std::to_string(room_member_count_locked(room.id));
}

std::string user_packet_locked(const char* type,
                               const std::shared_ptr<Client>& client) {
    return std::string(type) + "\t" + std::to_string(client->id) + "\t" +
           client->name_base64 + "\t" + client->avatar_base64 + "\t" +
           client->status_base64;
}

void send_room_list(const std::shared_ptr<Client>& client) {
    std::vector<std::string> packets;
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        packets.push_back("ROOM_LIST_BEGIN\t" + std::to_string(rooms.size()));
        std::vector<std::uint64_t> ids;
        ids.reserve(rooms.size());
        for (const auto& entry : rooms) {
            ids.push_back(entry.first);
        }
        std::sort(ids.begin(), ids.end());
        for (const auto id : ids) {
            packets.push_back(room_info_packet_locked(rooms.at(id)));
        }
        packets.push_back("ROOM_LIST_END");
    }
    for (const auto& packet : packets) {
        send_packet(client, packet);
    }
}

void send_room_info_to_all(std::uint64_t room_id) {
    std::string packet;
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        const auto found = rooms.find(room_id);
        if (found == rooms.end()) {
            return;
        }
        packet = room_info_packet_locked(found->second);
    }
    broadcast_all(packet);
}

void send_room_snapshot(const std::shared_ptr<Client>& client,
                        std::uint64_t room_id) {
    std::string room_state;
    std::vector<std::string> member_packets;
    std::vector<std::string> history_packets;
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        const auto found = rooms.find(room_id);
        if (found == rooms.end()) {
            return;
        }
        const Room& room = found->second;
        room_state = "ROOM_STATE\t" + std::to_string(room.id) + "\t" +
                     room.name_base64 + "\t" + room.image_base64 + "\t" +
                     std::to_string(room.owner_id);
        for (const auto& member : clients) {
            if ((member->ready || member->id == client->id) &&
                member->current_room_id == room_id) {
                member_packets.push_back(user_packet_locked("USER_JOIN", member));
            }
        }
        for (const auto& message : room.history) {
            history_packets.push_back(
                "CHAT_MESSAGE\t" + std::to_string(message.id) + "\t" +
                std::to_string(room_id) + "\t" + std::to_string(message.sender_id) +
                "\t" + message.sender_name_base64 + "\t" +
                message.sender_avatar_base64 + "\t" + message.created_at + "\t" +
                message.kind + "\t" + message.payload_base64);
        }
    }

    send_packet(client, "ROOM_RESET\t" + std::to_string(room_id));
    send_packet(client, room_state);
    for (const auto& packet : member_packets) {
        send_packet(client, packet);
    }
    send_packet(client, "HISTORY_BEGIN\t" + std::to_string(room_id) + "\t" +
                            std::to_string(history_packets.size()));
    for (const auto& packet : history_packets) {
        send_packet(client, packet);
    }
    send_packet(client, "HISTORY_END\t" + std::to_string(room_id));
}

bool valid_profile(const std::vector<std::string>& fields, bool hello) {
    const std::size_t min_size = hello ? 3 : 3;
    if (fields.size() < min_size || fields.size() > 4 || fields[1].empty()) {
        return false;
    }
    const std::string status = fields.size() == 4 ? fields[3] : "";
    return fields[1].size() <= MAX_NAME_BASE64 &&
           fields[2].size() <= MAX_IMAGE_BASE64 &&
           status.size() <= MAX_STATUS_BASE64 &&
           valid_base64(fields[1], false) && valid_base64(fields[2]) &&
           valid_base64(status);
}

bool finish_handshake(const std::shared_ptr<Client>& client) {
    send_packet(client, "WELCOME\t" + std::to_string(client->id) + "\t" +
                            std::to_string(PROTOCOL_VERSION) + "\t" +
                            (client->account_id == 0 ? "guest" : "account"));
    send_room_list(client);
    send_room_snapshot(client, 1);
    std::string join_packet;
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        client->ready = true;
        join_packet = user_packet_locked("USER_JOIN", client);
    }
    broadcast_room(1, join_packet, client->id);
    send_room_info_to_all(1);
    std::cout << "[join] id=" << client->id << " room=1 identity="
              << (client->account_id == 0 ? "guest" : "account")
              << " online=" << ready_clients().size() << '\n';
    return true;
}

bool handle_hello(const std::shared_ptr<Client>& client,
                  const std::vector<std::string>& fields) {
    if (!valid_profile(fields, true)) {
        std::cerr << "[protocol] id=" << client->id
                  << " rejected HELLO: INVALID_PROFILE fields=" << fields.size()
                  << '\n';
        send_error(client, "INVALID_PROFILE");
        return true;
    }
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        if (client->ready) {
            send_error(client, "ALREADY_CONNECTED");
            return true;
        }
        client->name_base64 = fields[1];
        client->avatar_base64 = fields[2];
        client->status_base64 = fields.size() == 4 ? fields[3] : "";
        client->account_id = 0;
        client->current_room_id = 1;
    }
    return finish_handshake(client);
}

bool handle_auth(const std::shared_ptr<Client>& client,
                 const std::vector<std::string>& fields) {
    const bool login = fields[0] == "AUTH_LOGIN";
    const bool registration = fields[0] == "AUTH_REGISTER";
    if ((!login && !registration) || (login && fields.size() != 3) ||
        (registration && fields.size() != 5) || fields[1].empty() ||
        fields[2].size() < 12 || fields[1].size() > MAX_NAME_BASE64 ||
        fields[2].size() > MAX_PASSWORD_BASE64 ||
        !valid_base64(fields[1], false) || !valid_base64(fields[2], false) ||
        (registration &&
         (fields[3].empty() || fields[3].size() > MAX_NAME_BASE64 ||
          fields[4].size() > MAX_IMAGE_BASE64 ||
          !valid_base64(fields[3], false) || !valid_base64(fields[4])))) {
        send_error(client, "AUTH_INVALID_REQUEST");
        return true;
    }

    AccountRecord account;
    std::string error;
    const bool success = login
        ? storage.login(fields[1], fields[2], account, error)
        : storage.register_account(fields[1], fields[2], fields[3], fields[4],
                                   account, error);
    if (!success) {
        const bool known = error == "AUTH_INVALID" || error == "ACCOUNT_EXISTS" ||
                           error == "PASSWORD_HASH_FAILED" ||
                           error == "AUTH_DATA_INVALID";
        if (!known) {
            std::cerr << "[storage] authentication failed: " << error << '\n';
        }
        send_error(client, known ? error : "STORAGE_ERROR");
        return true;
    }

    {
        std::lock_guard<std::mutex> lock(state_mutex);
        if (client->ready) {
            send_error(client, "ALREADY_CONNECTED");
            return true;
        }
        for (const auto& candidate : clients) {
            if (candidate.get() != client.get() && candidate->ready &&
                candidate->account_id == account.id) {
                send_error(client, "ACCOUNT_ALREADY_ONLINE");
                return true;
            }
        }
        client->id = account.id;
        client->account_id = account.id;
        client->name_base64 = account.display_name_base64;
        client->avatar_base64 = account.avatar_base64;
        client->status_base64 = account.status_base64;
        client->current_room_id = 1;
    }
    return finish_handshake(client);
}

bool move_client_to_room(const std::shared_ptr<Client>& client,
                         std::uint64_t new_room_id,
                         const std::string& password_base64) {
    std::uint64_t old_room_id = 0;
    std::string join_packet;
    bool owner_changed = false;
    std::uint64_t persisted_owner = 0;
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        const auto found = rooms.find(new_room_id);
        if (found == rooms.end()) {
            send_error(client, "ROOM_NOT_FOUND");
            return true;
        }
        if (!found->second.password_base64.empty() &&
            found->second.password_base64 != password_base64) {
            send_error(client, "ROOM_PASSWORD_INVALID");
            return true;
        }
        old_room_id = client->current_room_id;
        if (new_room_id != 1 && found->second.owner_id == 0) {
            found->second.owner_id = client->id;
            found->second.owner_persistent = client->account_id != 0;
            owner_changed = true;
            persisted_owner = client->account_id;
        }
        client->current_room_id = new_room_id;
        join_packet = user_packet_locked("USER_JOIN", client);
    }

    if (owner_changed) {
        std::string error;
        if (!storage.update_room_owner(new_room_id, persisted_owner, error)) {
            std::cerr << "[storage] room owner update failed: " << error << '\n';
            send_error(client, "STORAGE_ERROR");
        }
    }

    if (old_room_id != new_room_id) {
        broadcast_room(old_room_id, "USER_LEAVE\t" + std::to_string(client->id));
    }
    send_room_snapshot(client, new_room_id);
    if (old_room_id != new_room_id) {
        broadcast_room(new_room_id, join_packet, client->id);
    }
    send_room_info_to_all(old_room_id);
    send_room_info_to_all(new_room_id);
    return true;
}

bool process_packet(const std::shared_ptr<Client>& client, const std::string& line) {
    const auto fields = split_tabs(line);
    if (fields.empty() || fields[0].empty()) {
        send_error(client, "EMPTY_PACKET");
        return true;
    }
    if (fields[0] == "HELLO") {
        return handle_hello(client, fields);
    }
    if (fields[0] == "AUTH_LOGIN" || fields[0] == "AUTH_REGISTER") {
        return handle_auth(client, fields);
    }
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        if (!client->ready) {
            std::cerr << "[protocol] id=" << client->id
                      << " rejected-before-HELLO command=" << fields[0] << '\n';
            send_error(client, "HELLO_REQUIRED");
            return true;
        }
    }

    if (fields[0] == "CHAT") {
        const bool legacy = fields.size() == 2;
        const bool text_with_request = fields.size() == 3;
        const bool typed_message = fields.size() == 4;
        if ((!legacy && !text_with_request && !typed_message) ||
            fields.back().empty()) {
            send_error(client, "INVALID_MESSAGE");
            return true;
        }
        const std::string request_id = legacy ? "legacy" : fields[1];
        const std::string kind = typed_message ? fields[2] : "text";
        const std::string payload = fields.back();
        if ((!legacy && !valid_request_id(request_id)) ||
            !valid_message_payload(kind, payload)) {
            send_error(client, "INVALID_MESSAGE");
            return true;
        }
        const std::string timestamp = utc_timestamp();
        Message message{};
        std::uint64_t room_id = 0;
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            room_id = client->current_room_id;
            message.sender_id = client->id;
            message.sender_name_base64 = client->name_base64;
            message.sender_avatar_base64 = client->avatar_base64;
            message.created_at = timestamp;
            message.kind = kind;
            message.payload_base64 = payload;
        }
        StoredMessage stored;
        stored.room_id = room_id;
        stored.sender_id = message.sender_id;
        stored.sender_name_base64 = message.sender_name_base64;
        stored.sender_avatar_base64 = message.sender_avatar_base64;
        stored.created_at = message.created_at;
        stored.kind = message.kind;
        stored.payload_base64 = message.payload_base64;
        std::string storage_error;
        message.id = storage.add_message(stored, storage_error);
        if (message.id == 0) {
            std::cerr << "[storage] message insert failed: " << storage_error << '\n';
            send_error(client, "STORAGE_ERROR");
            return true;
        }
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            auto& history = rooms.at(room_id).history;
            history.push_back(message);
            while (history.size() > MAX_HISTORY_PER_ROOM) {
                history.pop_front();
            }
        }
        broadcast_room(
            room_id,
            "CHAT_MESSAGE\t" + std::to_string(message.id) + "\t" +
                std::to_string(room_id) + "\t" + std::to_string(message.sender_id) +
                "\t" + message.sender_name_base64 + "\t" +
                message.sender_avatar_base64 + "\t" + timestamp + "\t" +
                message.kind + "\t" + message.payload_base64);
        send_packet(client, "CHAT_ACK\t" + request_id + "\t" +
                                std::to_string(message.id) + "\t" + timestamp);
        return true;
    }

    if (fields[0] == "PROFILE") {
        if (!valid_profile(fields, false)) {
            send_error(client, "INVALID_PROFILE");
            return true;
        }
        std::uint64_t room_id = 0;
        std::uint64_t account_id = 0;
        std::string update_packet;
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            account_id = client->account_id;
        }
        if (account_id != 0) {
            std::string error;
            if (!storage.update_profile(account_id, fields[1], fields[2],
                                        fields.size() == 4 ? fields[3] : "", error)) {
                std::cerr << "[storage] profile update failed: " << error << '\n';
                send_error(client, "STORAGE_ERROR");
                return true;
            }
        }
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            client->name_base64 = fields[1];
            client->avatar_base64 = fields[2];
            client->status_base64 = fields.size() == 4 ? fields[3] : "";
            room_id = client->current_room_id;
            update_packet = user_packet_locked("USER_UPDATE", client);
        }
        broadcast_room(room_id, update_packet);
        return true;
    }

    if (fields[0] == "ROOM_LIST" && fields.size() == 1) {
        send_room_list(client);
        return true;
    }

    if (fields[0] == "ROOM_CREATE") {
        if (fields.size() != 4 || fields[1].empty() ||
            fields[1].size() > MAX_NAME_BASE64 ||
            fields[2].size() > MAX_IMAGE_BASE64 ||
            fields[3].size() > MAX_PASSWORD_BASE64 ||
            !valid_base64(fields[1], false) || !valid_base64(fields[2]) ||
            !valid_base64(fields[3])) {
            send_error(client, "INVALID_ROOM");
            return true;
        }
        std::uint64_t room_id = 0;
        std::string info_packet;
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            if (rooms.size() >= MAX_ROOMS) {
                send_error(client, "ROOM_LIMIT_REACHED");
                return true;
            }
            std::string error;
            room_id = storage.create_room(client->account_id, fields[1], fields[2],
                                          fields[3], error);
            if (room_id == 0) {
                std::cerr << "[storage] room insert failed: " << error << '\n';
                send_error(client, "STORAGE_ERROR");
                return true;
            }
            Room room{room_id, client->id, fields[1], fields[2], fields[3],
                      client->account_id != 0, {}};
            rooms.emplace(room_id, std::move(room));
            info_packet = room_info_packet_locked(rooms.at(room_id));
        }
        broadcast_all(info_packet);
        send_packet(client, "ROOM_CREATED\t" + std::to_string(room_id));
        return move_client_to_room(client, room_id, fields[3]);
    }

    if (fields[0] == "ROOM_JOIN") {
        if (fields.size() != 2 && fields.size() != 3) {
            send_error(client, "INVALID_ROOM");
            return true;
        }
        std::uint64_t room_id = 0;
        if (!parse_id(fields[1], room_id)) {
            send_error(client, "INVALID_ROOM");
            return true;
        }
        if (fields.size() == 3 &&
            (fields[2].size() > MAX_PASSWORD_BASE64 || !valid_base64(fields[2]))) {
            send_error(client, "INVALID_ROOM");
            return true;
        }
        return move_client_to_room(client, room_id,
                                   fields.size() == 3 ? fields[2] : "");
    }

    if (fields[0] == "ROOM_LEAVE" && fields.size() == 1) {
        return move_client_to_room(client, 1, "");
    }

    if (fields[0] == "ROOM" || fields[0] == "ROOM_UPDATE") {
        std::uint64_t room_id = 0;
        std::string name;
        std::string image;
        if (fields[0] == "ROOM" && fields.size() == 3) {
            std::lock_guard<std::mutex> lock(state_mutex);
            room_id = client->current_room_id;
            name = fields[1];
            image = fields[2];
        } else if (fields[0] == "ROOM_UPDATE" && fields.size() == 4 &&
                   parse_id(fields[1], room_id)) {
            name = fields[2];
            image = fields[3];
        } else {
            send_error(client, "INVALID_ROOM");
            return true;
        }
        if (name.empty() || name.size() > MAX_NAME_BASE64 ||
            image.size() > MAX_IMAGE_BASE64 || !valid_base64(name, false) ||
            !valid_base64(image)) {
            send_error(client, "INVALID_ROOM");
            return true;
        }
        std::string state_packet;
        std::string info_packet;
        std::uint64_t persisted_owner = 0;
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            const auto found = rooms.find(room_id);
            if (found == rooms.end()) {
                send_error(client, "ROOM_NOT_FOUND");
                return true;
            }
            if (found->second.owner_id != 0 && found->second.owner_id != client->id) {
                send_error(client, "ROOM_PERMISSION_DENIED");
                return true;
            }
            found->second.name_base64 = name;
            found->second.image_base64 = image;
            persisted_owner = found->second.owner_persistent
                                  ? found->second.owner_id : 0;
            state_packet = "ROOM_STATE\t" + std::to_string(room_id) + "\t" + name +
                           "\t" + image + "\t" +
                           std::to_string(found->second.owner_id);
            info_packet = room_info_packet_locked(found->second);
        }
        std::string error;
        if (!storage.update_room(room_id, persisted_owner, name, image, error)) {
            std::cerr << "[storage] room update failed: " << error << '\n';
            send_error(client, "STORAGE_ERROR");
            return true;
        }
        broadcast_room(room_id, state_packet);
        broadcast_all(info_packet);
        return true;
    }

    if (fields[0] == "PING" && fields.size() == 1) {
        send_packet(client, "PONG");
        return true;
    }
    if (fields[0] == "QUIT" && fields.size() == 1) {
        return false;
    }
    send_error(client, "UNKNOWN_COMMAND");
    return true;
}

void remove_client(const std::shared_ptr<Client>& client) {
    bool was_ready = false;
    std::uint64_t old_room_id = 0;
    std::vector<std::pair<std::uint64_t, std::uint64_t>> ownership_updates;
    {
        std::lock_guard<std::mutex> lock(state_mutex);
        was_ready = client->ready;
        old_room_id = client->current_room_id;
        clients.erase(std::remove_if(clients.begin(), clients.end(),
                                     [&](const std::shared_ptr<Client>& item) {
                                         return item.get() == client.get();
                                     }),
                      clients.end());
        for (auto& entry : rooms) {
            Room& room = entry.second;
            if (room.owner_id != client->id || room.owner_persistent) {
                continue;
            }
            room.owner_id = 0;
            for (const auto& candidate : clients) {
                if (candidate->ready && candidate->current_room_id == room.id) {
                    room.owner_id = candidate->id;
                    room.owner_persistent = candidate->account_id != 0;
                    break;
                }
            }
            ownership_updates.emplace_back(
                room.id, room.owner_persistent ? room.owner_id : 0);
        }
    }
    {
        std::lock_guard<std::mutex> lock(client->send_mutex);
        if (client->open) {
            client->open = false;
            if (client->ssl != nullptr) {
                SSL_shutdown(client->ssl);
                SSL_free(client->ssl);
                client->ssl = nullptr;
            }
            shutdown(client->socket, SHUT_RDWR);
            close(client->socket);
        }
    }
    if (was_ready) {
        broadcast_room(old_room_id, "USER_LEAVE\t" + std::to_string(client->id));
        for (const auto& update : ownership_updates) {
            const std::uint64_t room_id = update.first;
            std::string storage_error;
            if (!storage.update_room_owner(room_id, update.second, storage_error)) {
                std::cerr << "[storage] ownership transfer failed: "
                          << storage_error << '\n';
            }
            std::string state_packet;
            {
                std::lock_guard<std::mutex> lock(state_mutex);
                const auto found = rooms.find(room_id);
                if (found != rooms.end()) {
                    state_packet = "ROOM_STATE\t" + std::to_string(room_id) + "\t" +
                                   found->second.name_base64 + "\t" +
                                   found->second.image_base64 + "\t" +
                                   std::to_string(found->second.owner_id);
                }
            }
            if (!state_packet.empty()) {
                broadcast_room(room_id, state_packet);
            }
            send_room_info_to_all(room_id);
        }
        const bool old_room_updated = std::any_of(
            ownership_updates.begin(), ownership_updates.end(),
            [&](const auto& update) { return update.first == old_room_id; });
        if (!old_room_updated) {
            send_room_info_to_all(old_room_id);
        }
        std::cout << "[leave] id=" << client->id << " room=" << old_room_id
                  << " online=" << ready_clients().size() << '\n';
    }
}

void* handle_client(void* raw_argument) {
    std::unique_ptr<std::shared_ptr<Client>> argument(
        static_cast<std::shared_ptr<Client>*>(raw_argument));
    const std::shared_ptr<Client> client = *argument;
    std::string pending;
    pending.reserve(READ_BUFFER_SIZE);
    char buffer[READ_BUFFER_SIZE];
    bool keep_running = true;

    while (keep_running) {
        const ssize_t received = receive_some(client, buffer, sizeof(buffer));
        if (received < 0 && errno == EINTR) {
            continue;
        }
        if (received <= 0) {
            break;
        }
        pending.append(buffer, static_cast<std::size_t>(received));
        if (pending.size() > MAX_PACKET_SIZE && pending.find('\n') == std::string::npos) {
            send_error(client, "PACKET_TOO_LARGE");
            break;
        }
        std::size_t newline = 0;
        while (keep_running && (newline = pending.find('\n')) != std::string::npos) {
            std::string line = pending.substr(0, newline);
            pending.erase(0, newline + 1);
            if (!line.empty() && line.back() == '\r') {
                line.pop_back();
            }
            if (line.size() > MAX_PACKET_SIZE) {
                send_error(client, "PACKET_TOO_LARGE");
                keep_running = false;
            } else {
                keep_running = process_packet(client, line);
            }
        }
    }
    remove_client(client);
    return nullptr;
}

std::size_t client_count() {
    std::lock_guard<std::mutex> lock(state_mutex);
    return clients.size();
}

}  // namespace

int main(int argc, char* argv[]) {
    if (argc < 2) {
        std::cerr << "Usage: " << argv[0]
                  << " <port> [--db database-file] [--tls certificate key]\n";
        return EXIT_FAILURE;
    }
    char* end = nullptr;
    const long port = std::strtol(argv[1], &end, 10);
    if (*argv[1] == '\0' || *end != '\0' || port < 1 || port > 65535) {
        std::cerr << "Port must be an integer between 1 and 65535.\n";
        return EXIT_FAILURE;
    }

    std::string database_path = "chat.db";
    std::string certificate_path;
    std::string private_key_path;
    for (int index = 2; index < argc; ++index) {
        const std::string option = argv[index];
        if (option == "--db" && index + 1 < argc) {
            database_path = argv[++index];
        } else if (option == "--tls" && index + 2 < argc) {
            certificate_path = argv[++index];
            private_key_path = argv[++index];
        } else {
            std::cerr << "Unknown or incomplete option: " << option << '\n';
            return EXIT_FAILURE;
        }
    }
    if (!certificate_path.empty() &&
        !configure_tls(certificate_path, private_key_path)) {
        std::cerr << "Unable to configure TLS certificate/key.\n";
        return EXIT_FAILURE;
    }
    std::string storage_error;
    if (!storage.open(database_path, storage_error)) {
        std::cerr << "Unable to open SQLite database '" << database_path
                  << "': " << storage_error << '\n';
        return EXIT_FAILURE;
    }
    const auto stored_rooms = storage.load_rooms(storage_error);
    if (!storage_error.empty()) {
        std::cerr << "Unable to load rooms: " << storage_error << '\n';
        return EXIT_FAILURE;
    }
    for (const auto& stored_room : stored_rooms) {
        Room room{stored_room.id, stored_room.owner_account_id,
                  stored_room.name_base64, stored_room.image_base64,
                  stored_room.password_base64,
                  stored_room.owner_account_id != 0, {}};
        for (const auto& stored_message : stored_room.history) {
            room.history.push_back(Message{
                stored_message.id, stored_message.sender_id,
                stored_message.sender_name_base64,
                stored_message.sender_avatar_base64, stored_message.created_at,
                stored_message.kind, stored_message.payload_base64});
        }
        rooms.emplace(room.id, std::move(room));
    }
    signal(SIGPIPE, SIG_IGN);
    const int server_socket = socket(AF_INET, SOCK_STREAM, 0);
    if (server_socket < 0) {
        fatal("socket() failed");
    }
    int reuse_address = 1;
    setsockopt(server_socket, SOL_SOCKET, SO_REUSEADDR, &reuse_address,
               sizeof(reuse_address));

    sockaddr_in server_address{};
    server_address.sin_family = AF_INET;
    server_address.sin_addr.s_addr = htonl(INADDR_ANY);
    server_address.sin_port = htons(static_cast<std::uint16_t>(port));
    if (bind(server_socket, reinterpret_cast<sockaddr*>(&server_address),
             sizeof(server_address)) < 0) {
        close(server_socket);
        fatal("bind() failed");
    }
    if (listen(server_socket, static_cast<int>(MAX_CLIENTS)) < 0) {
        close(server_socket);
        fatal("listen() failed");
    }
    std::cout << "Chat server protocol=" << PROTOCOL_VERSION
              << " database=" << database_path
              << " transport=" << (tls_context == nullptr ? "tcp" : "tls")
              << " listening on 0.0.0.0:" << port << '\n';

    while (true) {
        sockaddr_in client_address{};
        socklen_t address_size = sizeof(client_address);
        const int client_socket = accept(
            server_socket, reinterpret_cast<sockaddr*>(&client_address), &address_size);
        if (client_socket < 0) {
            if (errno == EINTR) {
                continue;
            }
            std::cerr << "accept() failed: " << std::strerror(errno) << '\n';
            continue;
        }
        if (client_count() >= MAX_CLIENTS) {
            if (tls_context == nullptr) {
                const std::string full = "ERROR\tSERVER_FULL\n";
                send_all_socket(client_socket, full.data(), full.size());
            }
            close(client_socket);
            continue;
        }

        SSL* tls_session = nullptr;
        if (tls_context != nullptr) {
            tls_session = SSL_new(tls_context);
            if (tls_session == nullptr) {
                close(client_socket);
                continue;
            }
            SSL_set_fd(tls_session, client_socket);
            if (SSL_accept(tls_session) != 1) {
                std::cerr << "[tls] handshake failed\n";
                ERR_print_errors_fp(stderr);
                SSL_free(tls_session);
                close(client_socket);
                continue;
            }
        }

        const auto client =
            std::make_shared<Client>(client_socket, next_guest_id.fetch_add(1),
                                     tls_session);
        {
            std::lock_guard<std::mutex> lock(state_mutex);
            clients.push_back(client);
        }
        char address_text[INET_ADDRSTRLEN] = {};
        inet_ntop(AF_INET, &client_address.sin_addr, address_text,
                  sizeof(address_text));
        std::cout << "[connect] id=" << client->id << " from=" << address_text
                  << ':' << ntohs(client_address.sin_port) << '\n';
        pthread_t thread_id;
        auto* thread_argument = new std::shared_ptr<Client>(client);
        const int result = pthread_create(&thread_id, nullptr, handle_client,
                                          static_cast<void*>(thread_argument));
        if (result != 0) {
            std::cerr << "pthread_create() failed: " << std::strerror(result) << '\n';
            delete thread_argument;
            remove_client(client);
            continue;
        }
        pthread_detach(thread_id);
    }
}
