// Reads data/<case>.bars, written by gen_bars.py, and times a run: what universe.cpp and
// book.cpp share.
#pragma once
#include <reamer_research.hpp>
#include <sys/resource.h>
#include <chrono>
#include <cstdio>
#include <stdexcept>
#include <string>
#include <vector>
namespace rr = reamer_research;

struct BarsFile {
  std::vector<rr::Bar> all;   // tickers x bars, ticker by ticker
  rr::Universe universe;      // one span per ticker into all
  size_t tickers = 0, bars = 0;
};

inline BarsFile read_bars(const std::string& name) {
  std::string path = "data/" + name + ".bars";
  std::FILE* f = std::fopen(path.c_str(), "rb");
  if (!f) throw std::runtime_error("cannot read " + path + ": run python gen_bars.py " + name);
  int64_t head[2];
  BarsFile out;
  if (std::fread(head, sizeof head, 1, f) != 1) throw std::runtime_error("short file " + path);
  out.tickers = size_t(head[0]);
  out.bars = size_t(head[1]);
  out.all.resize(out.tickers * out.bars);
  if (std::fread(out.all.data(), sizeof(rr::Bar), out.all.size(), f) != out.all.size())
    throw std::runtime_error("short file " + path);
  std::fclose(f);
  for (size_t i = 0; i < out.tickers; ++i) {
    char id[24];
    std::snprintf(id, sizeof id, "T%05zu", i);
    out.universe.push_back({id, {out.all.data() + i * out.bars, out.bars}});
  }
  return out;
}

inline double seconds_since(std::chrono::steady_clock::time_point t0) {
  return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
}

inline long peak_rss_mb() {
  rusage u{};
  getrusage(RUSAGE_SELF, &u);
  return u.ru_maxrss / 1024;
}

// One JSON line on stdout; run.py adds the machine record and saves it.
inline void print_run(const BarsFile& b, double run_s, double strategy_s, size_t max_orders,
                      size_t max_actions, const rr::Summary& s) {
  std::printf("{\"tickers\": %zu, \"bars\": %zu, \"run_s\": %.1f, "
              "\"strategy_s\": %.1f, \"bars_per_s\": %.0f, \"max_orders_in_one_bar\": %zu, "
              "\"max_actions_in_one_bar\": %zu, \"peak_rss_mb\": %ld, \"total_orders\": %zu, "
              "\"filled_orders\": %zu, \"cancelled_orders\": %zu, \"rejected_orders\": %zu, "
              "\"trades\": %zu}\n",
              b.tickers, b.all.size(), run_s, strategy_s,
              double(b.all.size()) / run_s, max_orders, max_actions, peak_rss_mb(),
              s.total_orders, s.filled_orders, s.cancelled_orders, s.rejected_orders, s.trades);
}
