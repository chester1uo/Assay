// Streaming XNAS.ITCH book reconstruction over Databento's MBO record layout.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <map>
#include <queue>
#include <set>
#include <stdexcept>
#include <tuple>
#include <unordered_map>
#include <vector>

struct Record {
    uint8_t length, rtype;
    uint16_t publisher;
    uint32_t instrument;
    uint64_t event, order;
    int64_t price;
    uint32_t size;
    uint8_t flags, channel;
    char action, side;
    uint64_t receive;
    int32_t delta;
    uint32_t sequence;
};
static_assert(sizeof(Record) == 56);

constexpr uint8_t LAST = 128;
constexpr uint8_t SNAPSHOT = 32;
constexpr uint8_t BAD_CLOCK = 8;
constexpr uint8_t BAD_BOOK = 4;
constexpr int64_t UNDEFINED = std::numeric_limits<int64_t>::max();

struct Level {
    int64_t shares = 0, orders = 0, generation = 0;
};
struct Order {
    int64_t price;
    uint32_t shares;
    char side;
    int64_t born;
};
struct Touch {
    int64_t bid = 0, bid_size = 0, ask = 0, ask_size = 0;
    bool valid() const { return bid > 0 && ask > 0 && bid <= ask; }
    auto values() const { return std::tie(bid, bid_size, ask, ask_size); }
};

void write(std::FILE* out, const int64_t* values, size_t n) {
    if (std::fwrite(values, sizeof(int64_t), n, out) != n)
        throw std::runtime_error("could not write replay output");
}

struct ProbeRequest {
    int64_t start, end, price, side;
};

class QueueProbes {
    using Key = std::pair<char, int64_t>;
    using Expiry = std::pair<int64_t, size_t>;
    struct Position {
        int64_t anchor = 0, ahead = 0;
    };
    const std::vector<ProbeRequest>& requests;
    std::vector<Position> positions;
    std::map<Key, std::set<size_t>> active;
    std::priority_queue<Expiry, std::vector<Expiry>, std::greater<Expiry>> deadlines;
    size_t next = 0;
    std::FILE* out;
    const int64_t max_age;

    void emit(size_t id, int64_t time, int64_t kind, int64_t shares, int64_t sequence) {
        const int64_t row[] = {int64_t(id), time, kind, shares, positions[id].ahead, sequence};
        write(out, row, 6);
    }

    Key key(size_t id) const {
        return {char(requests[id].side), requests[id].price};
    }

    void expire(int64_t time) {
        while (!deadlines.empty() && deadlines.top().first <= time) {
            auto id = deadlines.top().second;
            deadlines.pop();
            auto it = active.find(key(id));
            if (it != active.end() && it->second.erase(id) && it->second.empty())
                active.erase(it);
        }
    }

public:
    enum Kind { ACCEPTED = 1, REJECTED, AHEAD_CANCEL, AHEAD_EXECUTION, OPPORTUNITY, INVALIDATED };

    QueueProbes(const std::vector<ProbeRequest>& probes, std::FILE* output, int64_t age)
        : requests(probes), positions(probes.size()), out(output), max_age(age) {}

    void before(int64_t time, const Touch& touch, int64_t quote, int64_t revision,
                const std::map<int64_t, Level>& bids, const std::map<int64_t, Level>& asks) {
        if (requests.empty())
            return;
        // Equal-clock book publications finish before a simulated admission.
        while (next < requests.size() && requests[next].start < time) {
            const auto id = next++;
            const auto& request = requests[id];
            expire(request.start);
            const bool bid = char(request.side) == 'B';
            if (!touch.valid() || quote < 0 || request.start - quote > max_age ||
                (bid ? request.price >= touch.ask : request.price <= touch.bid)) {
                emit(id, request.start, REJECTED, 0, 0);
                continue;
            }
            const auto& levels = bid ? bids : asks;
            auto level = levels.find(request.price);
            auto& position = positions[id];
            position = {revision, level == levels.end() ? 0 : level->second.shares};
            active[key(id)].insert(id);
            deadlines.emplace(request.end, id);
            emit(id, request.start, ACCEPTED, 0, 0);
        }
        expire(time);
    }

    void cancellation(const Order& order, const Record& record, bool execution) {
        if (active.empty())
            return;
        auto it = active.find({order.side, order.price});
        if (it == active.end())
            return;
        for (auto id : it->second) {
            auto& position = positions[id];
            if (order.born <= position.anchor) {
                position.ahead -= record.size;
                if (position.ahead < 0)
                    throw std::runtime_error("XNAS queue ahead quantity fell below zero");
                emit(id, record.receive, execution ? AHEAD_EXECUTION : AHEAD_CANCEL,
                     record.size, record.sequence);
            }
        }
    }

    void fill(const Order& order, const Record& record) {
        if (active.empty() || order.price != record.price || order.side != record.side)
            return;
        auto it = active.find({order.side, order.price});
        if (it == active.end())
            return;
        for (auto id : it->second) {
            const auto& position = positions[id];
            if (!position.ahead && order.born > position.anchor)
                emit(id, record.receive, OPPORTUNITY, record.size, record.sequence);
        }
    }

    void invalidate(int64_t time) {
        for (const auto& [price, ids] : active)
            for (auto id : ids)
                emit(id, time, INVALIDATED, 0, 0);
        active.clear();
    }

    bool armed() const { return !active.empty(); }
};

class Replay {
    using Levels = std::map<int64_t, Level>;
    std::unordered_map<uint64_t, Order> orders;
    Levels bids, asks;
    Touch touch;
    bool initialized = false;
    int64_t revision = 0, epoch = 0, quote_ns = -1;
    int64_t ofi = 0, updates = 0, buy = 0, sell = 0, unknown = 0;
    int64_t bid_add = 0, ask_add = 0, bid_cancel = 0, ask_cancel = 0;
    int64_t groups = 0, bad_groups = 0, resets = 0, trades = 0, rows = 0;
    size_t next = 0;
    const std::vector<int64_t>& queries;
    const int64_t open, close;
    const int depth;
    std::FILE* const trade_output;
    QueueProbes& queue;

    void clear(bool ready) {
        orders.clear();
        bids.clear();
        asks.clear();
        initialized = ready;
        quote_ns = -1;
        ++epoch;
    }

    static bool matching_record(const std::vector<Record>& batch, const Record& record, char action) {
        for (const auto& other : batch)
            if (other.action == action && other.sequence == record.sequence &&
                other.order == record.order && other.size == record.size)
                return true;
        return false;
    }

    void change(const Record& r, bool execution, bool count_flow) {
        if ((r.side != 'A' && r.side != 'B') || !r.size || !r.order ||
            r.price <= 0 || r.price == UNDEFINED)
            throw std::runtime_error("invalid XNAS order record");
        auto& levels = r.side == 'B' ? bids : asks;
        if (r.action == 'A') {
            const bool at_touch = levels.empty() || (r.side == 'B' ? r.price >= levels.rbegin()->first
                                                                  : r.price <= levels.begin()->first);
            if (!orders.emplace(r.order, Order{r.price, r.size, r.side, revision}).second)
                throw std::runtime_error("duplicate XNAS order");
            if (count_flow && at_touch)
                (r.side == 'B' ? bid_add : ask_add) += r.size;
            auto& level = levels[r.price];
            if (!level.orders)
                level.generation = revision;
            level.shares += r.size;
            ++level.orders;
            return;
        }
        auto it = orders.find(r.order);
        if (it == orders.end() || it->second.price != r.price || it->second.side != r.side ||
            it->second.shares < r.size)
            throw std::runtime_error("XNAS cancel disagrees with resting order");
        if (count_flow && !execution && r.price == (r.side == 'B' ? levels.rbegin()->first : levels.begin()->first))
            (r.side == 'B' ? bid_cancel : ask_cancel) += r.size;
        queue.cancellation(it->second, r, execution);
        auto& level = levels.at(r.price);
        level.shares -= r.size;
        it->second.shares -= r.size;
        if (!it->second.shares) {
            --level.orders;
            orders.erase(it);
        }
        if (!level.orders)
            levels.erase(r.price);
    }

    Touch top() const {
        Touch out;
        if (!bids.empty()) {
            out.bid = bids.rbegin()->first;
            out.bid_size = bids.rbegin()->second.shares;
        }
        if (!asks.empty()) {
            out.ask = asks.begin()->first;
            out.ask_size = asks.begin()->second.shares;
        }
        return out;
    }

    void trade(const Record& r) {
        if (!r.size || r.price <= 0 || r.price == UNDEFINED ||
            (r.side != 'B' && r.side != 'A' && r.side != 'N'))
            throw std::runtime_error("invalid XNAS trade print");
        if (r.side == 'B') buy += r.size;
        else if (r.side == 'A') sell += r.size;
        else unknown += r.size;
        ++trades;
        const int64_t row[] = {int64_t(r.event), int64_t(r.receive), r.sequence, r.price,
                               r.size, r.side, r.flags};
        write(trade_output, row, 7);
    }

    template <class Iterator>
    void levels(Iterator begin, Iterator end, bool valid) {
        for (int i = 0; i < depth; ++i) {
            int64_t row[4] = {};
            if (valid && begin != end) {
                const auto& [price, level] = *begin++;
                row[0] = price;
                row[1] = level.shares;
                row[2] = level.orders;
                row[3] = level.generation;
            }
            write(stdout, row, 4);
        }
    }

    void sample(int64_t time) {
        const bool valid = initialized && touch.valid();
        const int64_t header[] = {time, valid, quote_ns, epoch, ofi, updates, buy, sell, unknown,
                                  bid_add, ask_add, bid_cancel, ask_cancel};
        write(stdout, header, sizeof(header) / sizeof(header[0]));
        levels(bids.rbegin(), bids.rend(), valid);
        levels(asks.begin(), asks.end(), valid);
    }

public:
    Replay(const std::vector<int64_t>& times, int64_t from, int64_t to, int k, std::FILE* out,
           QueueProbes& probes)
        : queries(times), open(from), close(to), depth(k), trade_output(out), queue(probes) {}

    void consume(const std::vector<Record>& batch) {
        const auto& first = batch.front();
        const bool snapshot = first.flags & SNAPSHOT;
        constexpr uint64_t MAX_CLOCK = uint64_t(std::numeric_limits<int64_t>::max());
        const bool bootstrap = rows == 0 && first.action == 'R' &&
            (first.receive < uint64_t(open) || (snapshot && first.receive >= MAX_CLOCK));
        if (first.receive >= MAX_CLOCK && !bootstrap)
            throw std::runtime_error("undefined XNAS event clock outside bootstrap");
        int64_t time = bootstrap && first.receive >= MAX_CLOCK ? 0 : int64_t(first.receive);
        while (next < queries.size() && queries[next] < time)
            sample(queries[next++]);

        queue.before(time, touch, quote_ns, revision, bids, asks);
        ++groups;
        rows += batch.size();
        ++revision;
        bool invalid = !(batch.back().flags & LAST) && !(bootstrap && batch.size() == 1);
        for (const auto& r : batch) {
            invalid |= (r.flags & BAD_BOOK) || ((r.flags & BAD_CLOCK) && !bootstrap);
        }
        if (invalid) {
            ++bad_groups;
            queue.invalidate(time);
            clear(false);
            touch = {};
            return;
        }
        if (snapshot && first.action != 'R')
            throw std::runtime_error("XNAS snapshot must start with a clear in the same complete group");
        const Touch before = touch;
        const bool count_flow = !snapshot && first.action != 'R' && time >= open && time < close;
        for (const auto& r : batch) {
            switch (r.action) {
                case 'R':
                    queue.invalidate(time);
                    clear(true);
                    ++resets;
                    break;
                case 'A': case 'C':
                    if (initialized) {
                        const bool execution = r.action == 'C' && (count_flow || queue.armed()) &&
                            matching_record(batch, r, 'F');
                        change(r, execution, count_flow);
                    }
                    break;
                case 'T':
                    if (!snapshot && time >= open && time < close) trade(r);
                    break;
                case 'F':
                    if (queue.armed() && matching_record(batch, r, 'C')) {
                        auto order = orders.find(r.order);
                        if (order != orders.end() && r.size <= order->second.shares)
                            queue.fill(order->second, r);
                    }
                    break;
                case 'N': break;
                default: throw std::runtime_error("unsupported XNAS action");
            }
        }
        touch = top();
        if (before.valid() && !touch.valid())
            ++epoch;
        // A healthy execution can remove the final historical order on a
        // side while a hypothetical maker still rests there. Only an actual
        // crossed book, a clear, or a bad publication invalidates its queue.
        if (touch.ask > 0 && touch.bid > touch.ask)
            queue.invalidate(time);
        if (touch.valid() && (before.values() != touch.values() || quote_ns < 0)) {
            quote_ns = time;
            if (time >= open && time < close) {
                ++updates;
                if (before.valid() && first.action != 'R') {
                    ofi += (touch.bid >= before.bid ? touch.bid_size : 0)
                         - (touch.bid <= before.bid ? before.bid_size : 0)
                         - (touch.ask <= before.ask ? touch.ask_size : 0)
                         + (touch.ask >= before.ask ? before.ask_size : 0);
                }
            }
        }
    }

    void finish(int64_t input_records) {
        queue.before(close, touch, quote_ns, revision, bids, asks);
        if (!resets)
            throw std::runtime_error("XNAS input has no verified book initialization");
        while (next < queries.size())
            sample(queries[next++]);
        std::cerr << "{\"input_records\":" << input_records << ",\"records_through_close\":" << rows
                  << ",\"groups\":" << groups
                  << ",\"invalid_groups\":" << bad_groups << ",\"resets\":" << resets
                  << ",\"trade_prints\":" << trades << "}\n";
    }
};

bool same_group(const Record& a, const Record& b) {
    // F_LAST can terminate a publication spanning several ITCH sequences
    // in one capture packet. Keep those records together across reads.
    if (a.receive != b.receive || a.channel != b.channel)
        return false;
    // Databento may mark the Fill as LAST before emitting its synthetic
    // Cancel. Keep the execution and its book decrement at the same clock.
    return !(a.flags & LAST) || (a.action == 'F' && b.action == 'C' &&
                                 a.sequence == b.sequence && a.order == b.order && a.size == b.size);
}

int main(int argc, char** argv) {
    try {
        if (argc != 7 && argc != 11)
            throw std::runtime_error("expected sampling arguments and optional queue probe files");
        const size_t count = std::stoull(argv[2]);
        std::vector<int64_t> queries(count);
        std::FILE* in = std::fopen(argv[1], "rb");
        if (!in)
            throw std::runtime_error("cannot open replay query file");
        size_t n = std::fread(queries.data(), sizeof(int64_t), count, in);
        std::fclose(in);
        if (n != count)
            throw std::runtime_error("incomplete replay queries");
        auto* trades = std::fopen(argv[6], "wb");
        if (!trades)
            throw std::runtime_error("cannot open trade output");
        const auto open = std::stoll(argv[3]);
        const auto close = std::stoll(argv[4]);
        std::vector<ProbeRequest> requests;
        std::FILE* probe_output = nullptr;
        int64_t max_age = 0;
        if (argc == 11) {
            requests.resize(std::stoull(argv[8]));
            auto* source = std::fopen(argv[7], "rb");
            if (!source)
                throw std::runtime_error("cannot open queue probe requests");
            n = std::fread(requests.data(), sizeof(ProbeRequest), requests.size(), source);
            std::fclose(source);
            if (n != requests.size())
                throw std::runtime_error("incomplete queue probe requests");
            auto earliest = open;
            for (const auto& request : requests) {
                if (request.start < earliest || request.end <= request.start || request.end > close ||
                    request.price <= 0 || (request.side != 'A' && request.side != 'B'))
                    throw std::runtime_error("invalid XNAS queue probe request");
                earliest = request.start;
            }
            probe_output = std::fopen(argv[9], "wb");
            if (!probe_output)
                throw std::runtime_error("cannot open queue probe output");
            max_age = std::stoll(argv[10]);
        }
        QueueProbes probes(requests, probe_output, max_age);
        Replay replay(queries, open, close, std::stoi(argv[5]), trades, probes);
        Record records[32768], first{};
        std::vector<Record> group;
        uint64_t last_clock = 0;
        int64_t input_records = 0;
        bool have_source = false, reached_close = false;
        while ((n = std::fread(records, 1, sizeof(records), stdin))) {
            if (n % sizeof(Record))
                throw std::runtime_error("incomplete Databento MBO record");
            input_records += n / sizeof(Record);
            for (size_t i = 0; i < n / sizeof(Record); ++i) {
                const auto& r = records[i];
                if (r.length != sizeof(Record) / 4 || r.rtype != 160)
                    throw std::runtime_error("unexpected Databento MBO record layout");
                if (!have_source) {
                    first = r;
                    have_source = true;
                }
                if (std::tie(r.publisher, r.instrument, r.channel) !=
                    std::tie(first.publisher, first.instrument, first.channel))
                    throw std::runtime_error("expected single publisher, channel and instrument");
                if (r.receive < last_clock)
                    throw std::runtime_error("XNAS receive clock went backwards");
                const bool undefined = r.receive >= uint64_t(std::numeric_limits<int64_t>::max());
                if (!undefined)
                    last_clock = r.receive;
                if (!group.empty() && !same_group(group.back(), r)) {
                    replay.consume(group);
                    group.clear();
                }
                if (r.receive >= uint64_t(close) && !undefined) {
                    reached_close = true;
                    continue;  // drain the input pipe without processing post-close events
                }
                if (reached_close)
                    throw std::runtime_error("unexpected XNAS snapshot after the close");
                group.push_back(r);
            }
        }
        if (std::ferror(stdin))
            throw std::runtime_error("cannot read Databento MBO stream");
        if (!group.empty())
            replay.consume(group);
        if (!reached_close)
            throw std::runtime_error("XNAS file ends before the close; coverage is unverified");
        if (std::fclose(trades))
            throw std::runtime_error("cannot finish trade output");
        replay.finish(input_records);
        if (probe_output && std::fclose(probe_output))
            throw std::runtime_error("cannot finish queue probe output");
        if (std::fflush(stdout))
            throw std::runtime_error("cannot finish book output");
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
