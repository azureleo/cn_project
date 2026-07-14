#include "storage.hpp"

#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <openssl/rand.h>
#include <sqlite3.h>

#include <algorithm>
#include <array>
#include <climits>
#include <memory>
#include <utility>

namespace {

constexpr int PASSWORD_ITERATIONS = 120000;
constexpr std::size_t SALT_SIZE = 16;
constexpr std::size_t HASH_SIZE = 32;

struct StatementDeleter {
    void operator()(sqlite3_stmt* statement) const {
        if (statement != nullptr) {
            sqlite3_finalize(statement);
        }
    }
};

using Statement = std::unique_ptr<sqlite3_stmt, StatementDeleter>;

std::string column_text(sqlite3_stmt* statement, int column) {
    const auto* value = sqlite3_column_text(statement, column);
    return value == nullptr ? "" : reinterpret_cast<const char*>(value);
}

bool prepare(sqlite3* database, const char* sql, Statement& output,
             std::string& error) {
    sqlite3_stmt* raw = nullptr;
    const int result = sqlite3_prepare_v2(database, sql, -1, &raw, nullptr);
    if (result != SQLITE_OK) {
        error = sqlite3_errmsg(database);
        return false;
    }
    output.reset(raw);
    return true;
}

void bind_text(sqlite3_stmt* statement, int index, const std::string& value) {
    sqlite3_bind_text(statement, index, value.c_str(),
                      static_cast<int>(value.size()), SQLITE_TRANSIENT);
}

std::string to_hex(const unsigned char* data, std::size_t size) {
    static constexpr char HEX[] = "0123456789abcdef";
    std::string result(size * 2, '0');
    for (std::size_t index = 0; index < size; ++index) {
        result[index * 2] = HEX[data[index] >> 4];
        result[index * 2 + 1] = HEX[data[index] & 0x0f];
    }
    return result;
}

bool from_hex(const std::string& value, std::vector<unsigned char>& result) {
    if (value.size() % 2 != 0) {
        return false;
    }
    result.clear();
    result.reserve(value.size() / 2);
    for (std::size_t index = 0; index < value.size(); index += 2) {
        const auto digit = [](char character) -> int {
            if (character >= '0' && character <= '9') return character - '0';
            if (character >= 'a' && character <= 'f') return character - 'a' + 10;
            if (character >= 'A' && character <= 'F') return character - 'A' + 10;
            return -1;
        };
        const int high = digit(value[index]);
        const int low = digit(value[index + 1]);
        if (high < 0 || low < 0) {
            return false;
        }
        result.push_back(static_cast<unsigned char>((high << 4) | low));
    }
    return true;
}

bool derive_password(const std::string& password,
                     const unsigned char* salt, std::size_t salt_size,
                     std::array<unsigned char, HASH_SIZE>& output) {
    if (password.size() > static_cast<std::size_t>(INT_MAX) ||
        salt_size > static_cast<std::size_t>(INT_MAX)) {
        return false;
    }
    return PKCS5_PBKDF2_HMAC(
               password.c_str(), static_cast<int>(password.size()), salt,
               static_cast<int>(salt_size), PASSWORD_ITERATIONS, EVP_sha256(),
               static_cast<int>(output.size()), output.data()) == 1;
}

}  // namespace

Storage::~Storage() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (database_ != nullptr) {
        sqlite3_close(database_);
    }
}

bool Storage::execute_locked(const char* sql, std::string& error) {
    char* message = nullptr;
    const int result = sqlite3_exec(database_, sql, nullptr, nullptr, &message);
    if (result != SQLITE_OK) {
        error = message == nullptr ? sqlite3_errmsg(database_) : message;
        sqlite3_free(message);
        return false;
    }
    return true;
}

bool Storage::open(const std::string& path, std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (database_ != nullptr) {
        error = "database is already open";
        return false;
    }
    const int flags = SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE |
                      SQLITE_OPEN_FULLMUTEX;
    if (sqlite3_open_v2(path.c_str(), &database_, flags, nullptr) != SQLITE_OK) {
        error = database_ == nullptr ? "unable to allocate SQLite handle"
                                     : sqlite3_errmsg(database_);
        return false;
    }
    sqlite3_busy_timeout(database_, 3000);
    const char* schema =
        "PRAGMA foreign_keys=ON;"
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE IF NOT EXISTS accounts("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "username_b64 TEXT NOT NULL UNIQUE,"
        "password_salt TEXT NOT NULL,"
        "password_hash TEXT NOT NULL,"
        "display_name_b64 TEXT NOT NULL,"
        "avatar_b64 TEXT NOT NULL DEFAULT '',"
        "status_b64 TEXT NOT NULL DEFAULT '',"
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);"
        "CREATE TABLE IF NOT EXISTS rooms("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "owner_account_id INTEGER NOT NULL DEFAULT 0,"
        "name_b64 TEXT NOT NULL,"
        "image_b64 TEXT NOT NULL DEFAULT '',"
        "password_b64 TEXT NOT NULL DEFAULT '');"
        "CREATE TABLE IF NOT EXISTS messages("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "room_id INTEGER NOT NULL,"
        "sender_id INTEGER NOT NULL,"
        "sender_name_b64 TEXT NOT NULL,"
        "sender_avatar_b64 TEXT NOT NULL DEFAULT '',"
        "created_at TEXT NOT NULL,"
        "kind TEXT NOT NULL DEFAULT 'text',"
        "payload_b64 TEXT NOT NULL,"
        "FOREIGN KEY(room_id) REFERENCES rooms(id) ON DELETE CASCADE);"
        "CREATE INDEX IF NOT EXISTS messages_room_id_idx "
        "ON messages(room_id,id DESC);"
        "INSERT OR IGNORE INTO rooms(id,owner_account_id,name_b64,image_b64,password_b64) "
        "VALUES(1,0,'6riw67O4IOyxhO2MheuwqQ==','','');";
    return execute_locked(schema, error);
}

bool Storage::register_account(const std::string& username_base64,
                               const std::string& password_base64,
                               const std::string& display_name_base64,
                               const std::string& avatar_base64,
                               AccountRecord& account, std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    std::array<unsigned char, SALT_SIZE> salt{};
    std::array<unsigned char, HASH_SIZE> hash{};
    if (RAND_bytes(salt.data(), static_cast<int>(salt.size())) != 1 ||
        !derive_password(password_base64, salt.data(), salt.size(), hash)) {
        error = "PASSWORD_HASH_FAILED";
        return false;
    }
    Statement statement;
    if (!prepare(database_,
                 "INSERT INTO accounts(username_b64,password_salt,password_hash,"
                 "display_name_b64,avatar_b64,status_b64) VALUES(?,?,?,?,?,'')",
                 statement, error)) {
        return false;
    }
    bind_text(statement.get(), 1, username_base64);
    bind_text(statement.get(), 2, to_hex(salt.data(), salt.size()));
    bind_text(statement.get(), 3, to_hex(hash.data(), hash.size()));
    bind_text(statement.get(), 4, display_name_base64);
    bind_text(statement.get(), 5, avatar_base64);
    if (sqlite3_step(statement.get()) != SQLITE_DONE) {
        error = sqlite3_extended_errcode(database_) == SQLITE_CONSTRAINT_UNIQUE
                    ? "ACCOUNT_EXISTS" : sqlite3_errmsg(database_);
        return false;
    }
    account.id = static_cast<std::uint64_t>(sqlite3_last_insert_rowid(database_));
    account.username_base64 = username_base64;
    account.display_name_base64 = display_name_base64;
    account.avatar_base64 = avatar_base64;
    account.status_base64.clear();
    return true;
}

bool Storage::login(const std::string& username_base64,
                    const std::string& password_base64,
                    AccountRecord& account, std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    Statement statement;
    if (!prepare(database_,
                 "SELECT id,password_salt,password_hash,display_name_b64,avatar_b64,"
                 "status_b64 FROM accounts WHERE username_b64=?",
                 statement, error)) {
        return false;
    }
    bind_text(statement.get(), 1, username_base64);
    if (sqlite3_step(statement.get()) != SQLITE_ROW) {
        error = "AUTH_INVALID";
        return false;
    }
    std::vector<unsigned char> salt;
    std::vector<unsigned char> expected;
    if (!from_hex(column_text(statement.get(), 1), salt) ||
        !from_hex(column_text(statement.get(), 2), expected) ||
        expected.size() != HASH_SIZE) {
        error = "AUTH_DATA_INVALID";
        return false;
    }
    std::array<unsigned char, HASH_SIZE> actual{};
    if (!derive_password(password_base64, salt.data(), salt.size(), actual) ||
        CRYPTO_memcmp(actual.data(), expected.data(), expected.size()) != 0) {
        error = "AUTH_INVALID";
        return false;
    }
    account.id = static_cast<std::uint64_t>(sqlite3_column_int64(statement.get(), 0));
    account.username_base64 = username_base64;
    account.display_name_base64 = column_text(statement.get(), 3);
    account.avatar_base64 = column_text(statement.get(), 4);
    account.status_base64 = column_text(statement.get(), 5);
    return true;
}

bool Storage::update_profile(std::uint64_t account_id,
                             const std::string& display_name_base64,
                             const std::string& avatar_base64,
                             const std::string& status_base64,
                             std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    Statement statement;
    if (!prepare(database_,
                 "UPDATE accounts SET display_name_b64=?,avatar_b64=?,status_b64=? "
                 "WHERE id=?", statement, error)) {
        return false;
    }
    bind_text(statement.get(), 1, display_name_base64);
    bind_text(statement.get(), 2, avatar_base64);
    bind_text(statement.get(), 3, status_base64);
    sqlite3_bind_int64(statement.get(), 4, static_cast<sqlite3_int64>(account_id));
    if (sqlite3_step(statement.get()) != SQLITE_DONE) {
        error = sqlite3_errmsg(database_);
        return false;
    }
    return true;
}

std::vector<StoredRoom> Storage::load_rooms(std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    std::vector<StoredRoom> result;
    Statement room_statement;
    if (!prepare(database_,
                 "SELECT id,owner_account_id,name_b64,image_b64,password_b64 "
                 "FROM rooms ORDER BY id", room_statement, error)) {
        return result;
    }
    while (sqlite3_step(room_statement.get()) == SQLITE_ROW) {
        StoredRoom room;
        room.id = static_cast<std::uint64_t>(sqlite3_column_int64(room_statement.get(), 0));
        room.owner_account_id = static_cast<std::uint64_t>(
            sqlite3_column_int64(room_statement.get(), 1));
        room.name_base64 = column_text(room_statement.get(), 2);
        room.image_base64 = column_text(room_statement.get(), 3);
        room.password_base64 = column_text(room_statement.get(), 4);

        Statement message_statement;
        if (!prepare(database_,
                     "SELECT id,room_id,sender_id,sender_name_b64,sender_avatar_b64,"
                     "created_at,kind,payload_b64 FROM (SELECT * FROM messages "
                     "WHERE room_id=? ORDER BY id DESC LIMIT 100) ORDER BY id",
                     message_statement, error)) {
            result.clear();
            return result;
        }
        sqlite3_bind_int64(message_statement.get(), 1,
                           static_cast<sqlite3_int64>(room.id));
        while (sqlite3_step(message_statement.get()) == SQLITE_ROW) {
            StoredMessage message;
            message.id = static_cast<std::uint64_t>(
                sqlite3_column_int64(message_statement.get(), 0));
            message.room_id = static_cast<std::uint64_t>(
                sqlite3_column_int64(message_statement.get(), 1));
            message.sender_id = static_cast<std::uint64_t>(
                sqlite3_column_int64(message_statement.get(), 2));
            message.sender_name_base64 = column_text(message_statement.get(), 3);
            message.sender_avatar_base64 = column_text(message_statement.get(), 4);
            message.created_at = column_text(message_statement.get(), 5);
            message.kind = column_text(message_statement.get(), 6);
            message.payload_base64 = column_text(message_statement.get(), 7);
            room.history.push_back(std::move(message));
        }
        result.push_back(std::move(room));
    }
    return result;
}

std::uint64_t Storage::create_room(std::uint64_t owner_account_id,
                                   const std::string& name_base64,
                                   const std::string& image_base64,
                                   const std::string& password_base64,
                                   std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    Statement statement;
    if (!prepare(database_,
                 "INSERT INTO rooms(owner_account_id,name_b64,image_b64,password_b64) "
                 "VALUES(?,?,?,?)", statement, error)) {
        return 0;
    }
    sqlite3_bind_int64(statement.get(), 1,
                       static_cast<sqlite3_int64>(owner_account_id));
    bind_text(statement.get(), 2, name_base64);
    bind_text(statement.get(), 3, image_base64);
    bind_text(statement.get(), 4, password_base64);
    if (sqlite3_step(statement.get()) != SQLITE_DONE) {
        error = sqlite3_errmsg(database_);
        return 0;
    }
    return static_cast<std::uint64_t>(sqlite3_last_insert_rowid(database_));
}

bool Storage::update_room(std::uint64_t room_id, std::uint64_t owner_account_id,
                          const std::string& name_base64,
                          const std::string& image_base64,
                          std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    Statement statement;
    if (!prepare(database_,
                 "UPDATE rooms SET owner_account_id=?,name_b64=?,image_b64=? WHERE id=?",
                 statement, error)) {
        return false;
    }
    sqlite3_bind_int64(statement.get(), 1,
                       static_cast<sqlite3_int64>(owner_account_id));
    bind_text(statement.get(), 2, name_base64);
    bind_text(statement.get(), 3, image_base64);
    sqlite3_bind_int64(statement.get(), 4, static_cast<sqlite3_int64>(room_id));
    if (sqlite3_step(statement.get()) != SQLITE_DONE) {
        error = sqlite3_errmsg(database_);
        return false;
    }
    return true;
}

bool Storage::update_room_owner(std::uint64_t room_id,
                                std::uint64_t owner_account_id,
                                std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    Statement statement;
    if (!prepare(database_, "UPDATE rooms SET owner_account_id=? WHERE id=?",
                 statement, error)) {
        return false;
    }
    sqlite3_bind_int64(statement.get(), 1,
                       static_cast<sqlite3_int64>(owner_account_id));
    sqlite3_bind_int64(statement.get(), 2, static_cast<sqlite3_int64>(room_id));
    if (sqlite3_step(statement.get()) != SQLITE_DONE) {
        error = sqlite3_errmsg(database_);
        return false;
    }
    return true;
}

std::uint64_t Storage::add_message(const StoredMessage& message,
                                   std::string& error) {
    std::lock_guard<std::mutex> lock(mutex_);
    Statement statement;
    if (!prepare(database_,
                 "INSERT INTO messages(room_id,sender_id,sender_name_b64,"
                 "sender_avatar_b64,created_at,kind,payload_b64) VALUES(?,?,?,?,?,?,?)",
                 statement, error)) {
        return 0;
    }
    sqlite3_bind_int64(statement.get(), 1,
                       static_cast<sqlite3_int64>(message.room_id));
    sqlite3_bind_int64(statement.get(), 2,
                       static_cast<sqlite3_int64>(message.sender_id));
    bind_text(statement.get(), 3, message.sender_name_base64);
    bind_text(statement.get(), 4, message.sender_avatar_base64);
    bind_text(statement.get(), 5, message.created_at);
    bind_text(statement.get(), 6, message.kind);
    bind_text(statement.get(), 7, message.payload_base64);
    if (sqlite3_step(statement.get()) != SQLITE_DONE) {
        error = sqlite3_errmsg(database_);
        return 0;
    }
    const auto id = static_cast<std::uint64_t>(sqlite3_last_insert_rowid(database_));
    Statement cleanup;
    std::string cleanup_error;
    if (prepare(database_,
                "DELETE FROM messages WHERE room_id=? AND id NOT IN "
                "(SELECT id FROM messages WHERE room_id=? ORDER BY id DESC LIMIT 1000)",
                cleanup, cleanup_error)) {
        sqlite3_bind_int64(cleanup.get(), 1,
                           static_cast<sqlite3_int64>(message.room_id));
        sqlite3_bind_int64(cleanup.get(), 2,
                           static_cast<sqlite3_int64>(message.room_id));
        sqlite3_step(cleanup.get());
    }
    return id;
}
