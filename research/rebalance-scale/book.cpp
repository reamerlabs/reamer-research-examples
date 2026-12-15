// book.py in C++: 4,096 tickers, and every 21st bar sends 32,768 new resting limit orders and
// 32,768 modify_order actions that reprice the previous rebalance's orders into fills.
//
//   c++ -std=c++20 -O2 book.cpp -I$KIT/include -L$KIT/lib -lreamer_research
//       -Wl,-rpath,$KIT/lib -o book && ./book
//
// Needs data/book.bars (python gen_bars.py book) and a licence. `./book names` runs the same
// strategy on data/names.bars: 32,768 tickers, one order per ticker per rebalance.
#include "bars_file.hpp"

int main(int argc, char** argv) try {
  constexpr size_t kEvery = 21, kOrders = 32768;
  BarsFile b = read_bars(argc > 1 ? argv[1] : "book");
  const size_t per = kOrders / b.tickers;
  size_t k = 0, max_orders = 0, max_actions = 0;
  double strategy_s = 0;
  auto t0 = std::chrono::steady_clock::now();
  rr::Result r = rr::backtest([&](rr::Data& d) {
    if (++k % kEvery) return;
    auto ts = std::chrono::steady_clock::now();
    size_t actions = 0, orders = 0;
    for (const rr::OpenOrder& o : d.open_orders()) {
      d.modify_order(o.order_id, d[rr::Ticker(o.ticker_id)].close().back() * 1.02, 0, 0);
      ++actions;
    }
    for (size_t i = 0; i < b.tickers; ++i) {
      rr::Ticker t(i);
      double px = d[t].close().back() * 0.5;
      for (size_t j = 0; j < per; ++j) { d.buy_limit(px * (1 - double(j) * 0.001), 1, t); ++orders; }
    }
    max_orders = std::max(max_orders, orders);
    max_actions = std::max(max_actions, actions);
    strategy_s += seconds_since(ts);
  }, b.universe, {.lookback = 1, .initial_capital = 1e12, .costs = {.spread = 0.01}});
  print_run(b, seconds_since(t0), strategy_s, max_orders, max_actions, r.summary());
} catch (const std::exception& e) {
  std::fprintf(stderr, "%s\n", e.what());
  return 1;
}
