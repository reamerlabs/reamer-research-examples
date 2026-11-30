// Exogenous sidecar values for a live run, read the way a backtest reads them.
// python/live/live_exogenous.py is the same in Python.
//
// In a backtest, data.exogenous(ticker) is the ticker's most recent sidecar
// value at or before the current bar, or nullopt (EXOGENOUS_FORMAT.md,
// section 7). A live run gets the same from an ExoStore:
//
//   live_exogenous::ExoStore store({"SPY"});
//   store.load("SPY", "spy.exo.bin");          // the backtest's sidecar
//   store.set("SPY", now, R"({"vix":21.9})");  // a value as it arrives
//   store.at("SPY", bar.ts);                   // what data.exogenous("SPY") gives
//
// A value set live is stamped when it arrived, so it shows from the first bar
// at or after that time, never earlier. set() may be called from a feed
// thread while the strategy reads.
#pragma once

#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <map>
#include <mutex>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace live_exogenous {

// (ts, value) records from an .exo.bin, checked as the engine checks it.
inline std::vector<std::pair<int64_t, std::string>> read_sidecar(const std::filesystem::path& path) {
  std::ifstream in(path, std::ios::binary);
  if (!in) throw std::runtime_error(path.string() + ": cannot open the exogenous sidecar");
  std::string b((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
  const std::string name = path.string();
  if (b.size() < 24) throw std::runtime_error(name + ": too short for an exogenous sidecar");
  if (b.compare(0, 8, "RMREXOG1") != 0) throw std::runtime_error(name + ": not an exogenous sidecar");
  auto get = [&](size_t at, auto v) {
    std::memcpy(&v, b.data() + at, sizeof v);   // little-endian hosts: x86-64, arm64
    return v;
  };
  uint64_t n = get(8, uint32_t{}), blob_size = get(16, uint64_t{});
  uint64_t base = 24 + n * 24;
  if (b.size() < base + blob_size) throw std::runtime_error(name + ": truncated");
  std::vector<std::pair<int64_t, std::string>> out;
  out.reserve(n);
  for (uint64_t i = 0; i < n; ++i) {
    size_t e = size_t(24 + i * 24);
    int64_t ts = get(e, int64_t{});
    uint64_t off = get(e + 8, uint64_t{}), len = get(e + 16, uint32_t{});
    if (!out.empty() && ts <= out.back().first)
      throw std::runtime_error(name + ": entries not strictly ascending at " + std::to_string(ts));
    if (off + len > blob_size) throw std::runtime_error(name + ": an entry lies outside the blob");
    out.emplace_back(ts, b.substr(size_t(base + off), size_t(len)));
  }
  return out;
}

class ExoStore {
 public:
  explicit ExoStore(std::vector<std::string> tickers) : tickers_(tickers.begin(), tickers.end()) {}

  // The ticker's values from an .exo.bin; replaces what it had.
  void load(const std::string& ticker, const std::filesystem::path& path) {
    check(ticker);
    auto records = read_sidecar(path);
    std::lock_guard<std::mutex> lock(mu_);
    auto& values = values_[ticker];
    values.clear();
    for (auto& [ts, v] : records) values.emplace(ts, std::move(v));
  }

  // One value at epoch seconds ts; a value at a time already held replaces it,
  // as a repeated time does in a sidecar.
  void set(const std::string& ticker, int64_t ts, std::string value) {
    check(ticker);
    std::lock_guard<std::mutex> lock(mu_);
    values_[ticker][ts] = std::move(value);
  }

  // The most recent value at or before ts, or nullopt.
  std::optional<std::string> at(const std::string& ticker, int64_t ts) const {
    std::lock_guard<std::mutex> lock(mu_);
    auto t = values_.find(ticker);
    if (t == values_.end()) return std::nullopt;
    auto it = t->second.upper_bound(ts);
    if (it == t->second.begin()) return std::nullopt;
    return std::prev(it)->second;
  }

 private:
  void check(const std::string& ticker) const {
    if (!tickers_.count(ticker))
      throw std::invalid_argument("exogenous names a ticker not in this run: " + ticker);
  }

  std::set<std::string> tickers_;
  std::map<std::string, std::map<int64_t, std::string>> values_;
  mutable std::mutex mu_;
};

}  // namespace live_exogenous
