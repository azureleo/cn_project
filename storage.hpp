#pragma once

#include <cstdint>
#include <mutex>
#include <string>
#include <vector>

struct sqlite3;

struct AccountRecord {
    std::uint64_t id = 0;
    std::string username_base64;
    std::string display_name_base64;
    std::string avatar_base64;
    std::string status_base64;
};

struct StoredMessage {
    std::uint64_t id = 0;
    std::uint64_t room_id = 0;
    std::uint64_t sender_id = 0;
    std::string sender_name_base64;
    std::string sender_avatar_base64;
    std::string created_at;
    std::string kind;
    std::string payload_base64;
};

struct StoredRoom {
    std::uint64_t id = 0;
    std::uint64_t owner_account_id = 0;
    std::string name_base64;
    std::string image_base64;
    std::string password_base64;
    std::vector<StoredMessage> history;
};

class Storage {
public:
    Storage() = default;
    ~Storage();
    Storage(const Storage&) = delete;
    Storage& operator=(const Storage&) = delete;

    bool open(const std::string& path, std::string& error);
    bool register_account(const std::string& username_base64,
                          const std::string& password_base64,
                          const std::string& display_name_base64,
                          const std::string& avatar_base64,
                          AccountRecord& account, std::string& error);
    bool login(const std::string& username_base64,
               const std::string& password_base64,
               AccountRecord& account, std::string& error);
    bool update_profile(std::uint64_t account_id,
                        const std::string& display_name_base64,
                        const std::string& avatar_base64,
                        const std::string& status_base64,
                        std::string& error);

    std::vector<StoredRoom> load_rooms(std::string& error);
    std::uint64_t create_room(std::uint64_t owner_account_id,
                              const std::string& name_base64,
                              const std::string& image_base64,
                              const std::string& password_base64,
                              std::string& error);
    bool update_room(std::uint64_t room_id, std::uint64_t owner_account_id,
                     const std::string& name_base64,
                     const std::string& image_base64,
                     std::string& error);
    bool update_room_owner(std::uint64_t room_id, std::uint64_t owner_account_id,
                           std::string& error);
    std::uint64_t add_message(const StoredMessage& message, std::string& error);

private:
    bool execute_locked(const char* sql, std::string& error);

    sqlite3* database_ = nullptr;
    std::mutex mutex_;
};
