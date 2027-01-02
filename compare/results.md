| The worker dies, and | Action | Plain loop | LangGraph | DBOS | Latch |
|---|---|---|---|---|---|
| the request got lost | refund | once | once | once | once |
| the request got lost | parcel | once | once | once | once |
| the request got lost | email | once | once | once | once, and a person was asked |
| the reply got lost | refund | twice | once | once | once |
| the reply got lost | parcel | twice | once | once | once |
| the reply got lost | email | twice | twice | twice | once, and a person was asked |
| the request is late | refund | twice | once | once | once |
| the request is late | parcel | twice | twice | once in 1, twice in 99 | once |
| the request is late | email | twice | twice | twice | once, and a person was asked |

100 runs for each box, on 2027-01-02.

latch 0.1.0, langgraph 1.3.6, langgraph-checkpoint-postgres 3.3.1, dbos 3.9.0. Apple M2 Pro, 10 processors, macOS 26.2, Python 3.13.9.
