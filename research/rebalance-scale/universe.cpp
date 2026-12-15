// universe.py in C++: 3,000 stocks over 20 years of daily bars, rebalanced every 21 bars to
// equal money in every name, one market order per name that has drifted, all in one bar.
//
//   c++ -std=c++20 -O2 universe.cpp -I$KIT/include -L$KIT/lib -lreamer_research
//       -Wl,-rpath,$KIT/lib -o universe && ./universe
//
// Needs data/universe.bars (python gen_bars.py universe) and a licence.
#include <cmath>
#include "bars_file.hpp"

int main() try {
  constexpr size_t kEvery = 21;
  constexpr double kPerName = 100'000.0;
  BarsFile b = read_bars("universe");
  size_t k = 0, max_orders = 0;
  double strategy_s = 0;
  auto t0 = std::chrono::steady_clock::now();
  rr::Result r = rr::backtest([&](rr::Data& d) {
    if (k++ % kEvery) return;
    auto ts = std::chrono::steady_clock::now();
    size_t n = 0;
    for (size_t i = 0; i < b.tickers; ++i) {
      rr::Ticker t(i);
      double delta = std::trunc(kPerName / d[t].close().back()) - d.position(t);
      if (delta > 0) { d.buy_market(delta, t); ++n; }
      else if (delta < 0) { d.sell_market(-delta, t); ++n; }
    }
    max_orders = std::max(max_orders, n);
    strategy_s += seconds_since(ts);
  }, b.universe, {.lookback = 1, .initial_capital = 1e9,
                  .costs = {.commission_per_unit = 0.005, .spread = 0.01}});
  print_run(b, seconds_since(t0), strategy_s, max_orders, 0, r.summary());
} catch (const std::exception& e) {
  std::fprintf(stderr, "%s\n", e.what());
  return 1;
}
