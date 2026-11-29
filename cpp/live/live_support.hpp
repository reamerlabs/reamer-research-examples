// The operating-system pieces live_paper.cpp needs, for Linux, macOS and
// Windows: a line-based client for the receiver's bar channel, and starting
// and stopping the receiver process. An address is a Unix socket path or
// "tcp://127.0.0.1:PORT"; Python on Windows has no Unix sockets, so there the
// receiver listens on loopback ports.
#pragma once

#include <chrono>
#include <cstring>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#ifdef _MSC_VER
#pragma comment(lib, "ws2_32.lib")
#endif
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

namespace live_support {

#ifdef _WIN32
using socket_t = SOCKET;
constexpr socket_t kNoSocket = INVALID_SOCKET;
inline void close_socket(socket_t s) { ::closesocket(s); }
inline void start_sockets() {
  static const bool ok = [] { WSADATA d; return WSAStartup(MAKEWORD(2, 2), &d) == 0; }();
  if (!ok) throw std::runtime_error("Winsock failed to start");
}
#else
using socket_t = int;
constexpr socket_t kNoSocket = -1;
inline void close_socket(socket_t s) { ::close(s); }
inline void start_sockets() {}
#endif

inline bool is_tcp(const std::string& address) { return address.rfind("tcp://", 0) == 0; }

// Connects to address once; kNoSocket if nothing listens there yet.
inline socket_t try_connect(const std::string& address) {
  start_sockets();
  socket_t s = kNoSocket;
  if (is_tcp(address)) {
    sockaddr_in in{};
    in.sin_family = AF_INET;
    in.sin_port = htons(static_cast<unsigned short>(std::stoi(address.substr(address.rfind(':') + 1))));
    in.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    s = ::socket(AF_INET, SOCK_STREAM, 0);
    if (s != kNoSocket && ::connect(s, reinterpret_cast<sockaddr*>(&in), sizeof in) != 0) {
      close_socket(s);
      s = kNoSocket;
    }
    return s;
  }
#ifndef _WIN32
  sockaddr_un un{};
  un.sun_family = AF_UNIX;
  std::strncpy(un.sun_path, address.c_str(), sizeof(un.sun_path) - 1);
  s = ::socket(AF_UNIX, SOCK_STREAM, 0);
  if (s != kNoSocket && ::connect(s, reinterpret_cast<sockaddr*>(&un), sizeof un) != 0) {
    close_socket(s);
    s = kNoSocket;
  }
#endif
  return s;
}

// A loopback address with a port the system just handed out.
inline std::string free_loopback_address() {
  start_sockets();
  socket_t s = ::socket(AF_INET, SOCK_STREAM, 0);
  sockaddr_in in{};
  in.sin_family = AF_INET;
  in.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  ::bind(s, reinterpret_cast<sockaddr*>(&in), sizeof in);
#ifdef _WIN32
  int len = sizeof in;
#else
  socklen_t len = sizeof in;
#endif
  ::getsockname(s, reinterpret_cast<sockaddr*>(&in), &len);
  close_socket(s);
  return "tcp://127.0.0.1:" + std::to_string(ntohs(in.sin_port));
}

// One text line out, one text line back.
class LineSocket {
 public:
  // Retries for up to wait_ms, so a receiver that is still starting is found.
  LineSocket(const std::string& address, int wait_ms) {
    for (int waited = 0; (s_ = try_connect(address)) == kNoSocket && waited < wait_ms; waited += 50)
      std::this_thread::sleep_for(std::chrono::milliseconds(50));
    if (s_ == kNoSocket) throw std::runtime_error("cannot connect to " + address);
  }
  ~LineSocket() { if (s_ != kNoSocket) close_socket(s_); }
  LineSocket(const LineSocket&) = delete;
  LineSocket& operator=(const LineSocket&) = delete;

  std::string ask(const std::string& line) {
    for (size_t sent = 0; sent < line.size();) {
      const auto n = ::send(s_, line.data() + sent, static_cast<int>(line.size() - sent), 0);
      if (n <= 0) throw std::runtime_error("bar channel write failed");
      sent += static_cast<size_t>(n);
    }
    std::string reply;
    for (char c; reply.empty() || reply.back() != '\n';) {
      if (::recv(s_, &c, 1, 0) != 1) throw std::runtime_error("bar channel closed");
      reply += c;
    }
    return reply;
  }

 private:
  socket_t s_ = kNoSocket;
};

// A child process, stopped when this goes out of scope however main() ends.
class Process {
 public:
  Process() = default;
  explicit Process(const std::vector<std::string>& argv) {
#ifdef _WIN32
    std::string cmd;  // Microsoft's argv quoting, for paths with spaces
    for (const auto& a : argv) {
      if (!cmd.empty()) cmd += ' ';
      cmd += '"';
      for (char c : a) cmd += (c == '"') ? std::string("\\\"") : std::string(1, c);
      cmd += '"';
    }
    STARTUPINFOA si{};
    si.cb = sizeof si;
    PROCESS_INFORMATION pi{};
    if (!CreateProcessA(nullptr, cmd.data(), nullptr, nullptr, FALSE, 0, nullptr, nullptr, &si, &pi))
      throw std::runtime_error("cannot start " + argv[0] + " (is Python on PATH?)");
    CloseHandle(pi.hThread);
    process_ = pi.hProcess;
#else
    pid_ = fork();
    if (pid_ == 0) {
      std::vector<char*> args;
      for (const auto& a : argv) args.push_back(const_cast<char*>(a.c_str()));
      args.push_back(nullptr);
      execvp(args[0], args.data());
      _exit(127);
    }
#endif
  }
  Process(const Process&) = delete;
  Process& operator=(const Process&) = delete;

  // SIGTERM, then SIGKILL if it has not exited within three seconds. Windows
  // has no SIGTERM to send a console program, so there it is terminated.
  ~Process() {
#ifdef _WIN32
    if (!process_) return;
    TerminateProcess(process_, 0);
    WaitForSingleObject(process_, 3000);
    CloseHandle(process_);
#else
    if (pid_ <= 0) return;
    kill(pid_, SIGTERM);
    for (int i = 0; i < 60; ++i) {
      if (waitpid(pid_, nullptr, WNOHANG) == pid_) return;
      std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }
    kill(pid_, SIGKILL);
    waitpid(pid_, nullptr, 0);
#endif
  }

  Process(Process&& o) noexcept { swap(o); }
  Process& operator=(Process&& o) noexcept { swap(o); return *this; }

 private:
  void swap(Process& o) noexcept {
#ifdef _WIN32
    std::swap(process_, o.process_);
#else
    std::swap(pid_, o.pid_);
#endif
  }
#ifdef _WIN32
  HANDLE process_ = nullptr;
#else
  pid_t pid_ = 0;
#endif
};

// The Python interpreter's usual name: python3, or python on Windows.
inline const char* python() {
#ifdef _WIN32
  return "python";
#else
  return "python3";
#endif
}

}  // namespace live_support
