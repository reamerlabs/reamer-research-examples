// Paper trading from C++ with Reamer Research alone: the quickstart's rule,
// live. python/live/live_paper.py is the same program in Python.
//
// Reamer Research makes no network calls and reads no market data feed.
// Going live takes three parts, and this program has all of them:
//   1. A bar source. Here, a CSV replayed one closed bar at a time; a live
//      feed calls the same step() with each bar as it closes.
//   2. Your strategy. The quickstart's ATR band rule, over a rolling window
//      of the last 20 bars, as a backtest's on_bar sees it.
//   3. rr::Relay, which sends the orders the rule makes to a receiver over a
//      Unix socket (loopback TCP on Windows) and reads the fills back as
//      positions.
//
// The receiver is python/live/relay_receiver.py (standard library only),
// started by this program with a PaperBroker that fills against the bars.
// It also listens on a bar channel ("<socket>.bars", or a second loopback
// port on Windows), where this program marks each bar so
// the broker can fill what rests. For real orders, put your broker's API
// behind the receiver instead; a broker needs no bar channel.
//
//   ./live_paper                       # replay python/sample_data/SAMPLE_5min.csv
//   ./live_paper bars.csv              # replay your own bars
//   ./live_paper bars.csv --no-receiver /tmp/r.sock
//                                      # use a receiver you started yourself:
//                                      #   python3 python/live/relay_receiver.py /tmp/r.sock
//   live_paper.exe bars.csv --no-receiver tcp://127.0.0.1:47380 --bars tcp://127.0.0.1:47381
//                                      # the same on Windows
//   ./live_paper --exogenous spy.exo.bin
//                                      # the backtest's sidecar: the value
//                                      # at or before each bar, printed as it
//                                      # changes (live_exogenous.hpp)
//
// The relay needs a Reamer Research licence: Evaluation Mode has no live
// trading, so rr::Relay throws a licence error until one is activated.
// Linux, macOS and Windows. live_support.hpp holds the operating-system parts.
#include <reamer_research.hpp>

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <iostream>
#include <optional>
#include <string>
#include <thread>
#include <vector>

#include "../examples/sample_bars.hpp"
#include "live_exogenous.hpp"
#include "live_support.hpp"
namespace rr = reamer_research;
namespace fs = std::filesystem;

constexpr size_t kLookback = 20;

// The last kLookback bars, oldest first and zero-padded while it fills, as a
// backtest's window is.
struct Window {
  std::vector<rr::Bar> bars = std::vector<rr::Bar>(kLookback);
  void push(const rr::Bar& b) {
    std::rotate(bars.begin(), bars.begin() + 1, bars.end());
    bars.back() = b;
  }
};

// The quickstart's rule (examples/quickstart.cpp), on the window and the
// position the relay reports.
std::optional<rr::Order> atr_bands(const Window& w, double position) {
  const auto& b = w.bars;
  if (b[0].close == 0) return std::nullopt;          // warm-up: the window is still filling
  double atr = 0, sum = b[0].close;
  for (size_t i = 1; i < b.size(); ++i) {
    atr += std::max(b[i].high, b[i - 1].close) - std::min(b[i].low, b[i - 1].close);
    sum += b[i].close;
  }
  atr /= double(b.size() - 1);
  double mid = sum / double(b.size()), px = b.back().close;
  if (position == 0 && px < mid - 2 * atr) return rr::buy_market(10).bracket(mid, px - 2 * atr);
  if (position == 0 && px > mid + 2 * atr) return rr::sell_market(10).bracket(mid, px + 2 * atr);
  return std::nullopt;
}

// The receiver's bar channel: one line per bar, answered "ok <fills so far>".
class BarChannel {
 public:
  explicit BarChannel(const std::string& address) : socket_(address, 5000) {}

  // Mark one bar after the relay messages sent so far; returns fills so far.
  long mark(uint64_t messages_sent, const std::string& instrument, const rr::Bar& b) {
    char line[256];
    std::snprintf(line, sizeof line, "%llu %s %lld %.17g %.17g %.17g %.17g\n",
                  static_cast<unsigned long long>(messages_sent), instrument.c_str(),
                  static_cast<long long>(b.ts), b.open, b.high, b.low, b.close);
    std::string reply = socket_.ask(line);
    if (reply.rfind("ok ", 0) != 0) throw std::runtime_error("receiver: " + reply);
    return std::stol(reply.substr(3));
  }

 private:
  live_support::LineSocket socket_;
};

// Start python/live/relay_receiver.py on the two addresses. BarChannel's
// connect retries until it is listening.
live_support::Process start_receiver(const std::string& relay, const std::string& bars) {
  fs::path script;
  for (const char* up : {".", "..", "../..", "../../.."}) {
    auto p = fs::path(up) / "python" / "live" / "relay_receiver.py";
    if (fs::exists(p)) { script = p; break; }
  }
  if (script.empty()) throw std::runtime_error("python/live/relay_receiver.py not found; run from the kit");
  return live_support::Process({live_support::python(), script.string(), relay, "--bars", bars});
}

std::string utc(int64_t epoch) {
  std::time_t t = epoch;
  std::tm tm{};
#ifdef _WIN32
  gmtime_s(&tm, &t);
#else
  gmtime_r(&t, &tm);
#endif
  char out[20];
  std::strftime(out, sizeof out, "%Y-%m-%d %H:%M", &tm);
  return out;
}

int main(int argc, char** argv) try {
  fs::path csv = sample_bars(argc, argv);
#ifdef _WIN32
  std::string sock = live_support::free_loopback_address();
  std::string bars_at = live_support::free_loopback_address();
#else
  std::string sock = (fs::temp_directory_path() / "reamer-live-paper-cpp.sock").string();
  std::string bars_at = sock + ".bars";
#endif
  bool own_receiver = true, bars_given = false;
  std::string exo_path;
  for (int i = 1; i < argc; ++i) {
    if (std::strcmp(argv[i], "--no-receiver") == 0 && i + 1 < argc) {
      sock = argv[++i], own_receiver = false;
      if (!bars_given) bars_at = sock + ".bars";
    } else if (std::strcmp(argv[i], "--bars") == 0 && i + 1 < argc) {
      bars_at = argv[++i], bars_given = true;
    } else if (std::strcmp(argv[i], "--exogenous") == 0 && i + 1 < argc) {
      exo_path = argv[++i];
    }
  }
  if (!own_receiver && live_support::is_tcp(sock) && !bars_given)
    throw std::runtime_error("a tcp:// receiver needs --bars tcp://127.0.0.1:PORT as well");
  live_support::Process receiver;
  if (own_receiver) receiver = start_receiver(sock, bars_at);

  const std::string ticker = "SAMPLE";
  live_exogenous::ExoStore exogenous({ticker});
  if (!exo_path.empty()) exogenous.load(ticker, exo_path);
  std::optional<std::string> shown;
  long fills = 0;
  BarChannel bars(bars_at);
  rr::Relay relay(sock, {ticker});
  Window window;
  for (const rr::Bar& bar : rr::load_csv(csv)) {
    fills = bars.mark(relay.messages_sent(), ticker, bar);  // fill what rests from earlier bars
    relay.poll(0);                                           // and read those fills back
    window.push(bar);
    if (auto value = exogenous.at(ticker, bar.ts); value != shown) {  // what on_bar would read
      shown = value;
      std::cout << utc(bar.ts) << " exogenous " << value.value_or("(none)") << '\n';
    }
    double position = relay.positions()[0].qty;
    if (auto order = atr_bands(window, position)) {
      auto ids = relay.send(*order);
      std::cout << utc(bar.ts) << " sent order " << ids.front() << ", position " << position << '\n';
    }
  }
  relay.poll(100);
  auto state = relay.positions()[0];
  std::cout << fills << " fills, " << relay.orders_sent() << " orders sent, position " << state.qty
            << " at " << state.avg_entry_price << '\n';
} catch (const std::exception& e) {
  std::cerr << e.what() << '\n';
  return 1;
}
