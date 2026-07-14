CXX ?= g++
CXXFLAGS ?= -std=c++17 -O2 -Wall -Wextra -Wpedantic
LDLIBS ?= -pthread -lsqlite3 -lssl -lcrypto
SOURCES := multi_server.cc storage.cc

.PHONY: all clean

all: multi_server

multi_server: $(SOURCES) storage.hpp
	$(CXX) $(CXXFLAGS) $(SOURCES) -o $@ $(LDLIBS)

clean:
	rm -f multi_server
