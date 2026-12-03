# A Treatise on Literate Object-Oriented Programming

This is the single-volume condensation of two field treatises -- one on
object-oriented design, one on readable and literate code -- each synthesized
from the foundational literature of its field. It is a manual on how to program,
not a survey. Nearly every rule here is conditional, with documented exceptions;
distinguish real violations from those exceptions before enforcing anything.

The governing test for every choice in this document: **choose the form that
lets a capable future reader understand and safely change the required behavior
in the least total time.**

## 1. Optimize the Reader's Time

Readable code minimizes the time a capable colleague needs to build a
correct-enough mental model to change the program, find defects, and predict
consequences. This is more demanding than making each line easy to paraphrase: a
locally obvious line can participate in a globally obscure design, and a longer
local explanation can make a difficult system easier to change.

Understanding means being able to answer practical questions: What result is
this code responsible for? Which inputs and states determine it? In what order
can events occur? Which facts are stable contracts and which are implementation
details? Where should a change be made, and what else can it affect? How will a
defect present itself?

Maintenance consumes 50-75% of software cost, and comprehension is roughly half
of maintenance effort. Empirically, total text volume predicts comprehension
difficulty better than cyclomatic complexity; automated restructuring that
lowers branch counts while growing text does not help. **Delocalized plans** --
related steps scattered across remote modules -- force the reader to assemble
the interaction in working memory; localizing a precondition check, mutation,
and failure policy in one owner removes that tax.

Programmers expect readability to follow from brevity, strict style rules,
minimal comments, and small functions. Each device helps only when it reduces
comprehension time. Every variable, helper, comment, class, and layer is another
element to inspect; it earns its cost when it names a non-obvious concept, hides
mechanics irrelevant to the caller, separates an independent supporting problem,
shortens the lifetime of mutable state, states a contract or reason absent from
the code, or creates an independently testable operation. An element that only
renames one obvious operation or forwards to another location creates navigation
without leverage.

```python
# Mechanical brevity forces cognitive simulation
def process_user_bad(u: dict[str, str | int]) -> bool:
    return bool(u.get("a") and int(u.get("age", 0)) >= 18 and not u.get("b"))


# Named conditions make each rule traceable
def process_user(user: dict[str, str | int]) -> bool:
    is_active = bool(user.get("active"))
    is_adult = int(user.get("age", 0)) >= 18
    is_banned = bool(user.get("banned"))
    return is_active and is_adult and not is_banned


assert process_user({"active": 1, "age": 20, "banned": 0})
```

Context matters but does not reduce readability to taste: a choice can be tested
against plausible misreadings, the state a reader must track, and the number of
locations needed to predict a change. This applies to solo and "throwaway" code
too -- the author becomes an unfamiliar reader with time, and disposable
programs outlive their intended use. It also limits compulsive cleanup: if the
intended reader can already understand and safely change the code, another
abstraction may cost more than it saves.

## 2. Names

A name appears at every use, so it should state the fact that matters wherever
the value travels. Prefer specific verbs and nouns: `fetch_page`, `num_nodes`,
`kill`, `pause` distinguish mechanism and consequence that `get`, `size`, `stop`
leave open. Length follows scope: `i` is fine for a tiny visible loop; a value
alive across a long function or module needs a name that preserves its role
after its declaration is out of view.

A strong name creates useful redundancy -- `sum_squares` receiving an unsquared
term looks wrong, so the name becomes a local defect detector. Conversely,
confusable names of identical primitive type (`new_line` scanner state vs
`next_line` line-ending character) invite syntactically legal blunders that pass
every check. Name semantic distinctions explicitly.

Encode units and hazardous state where confusion is plausible and consequential:
`timeout_ms`, `size_mb`, `plaintext_password`, `unescaped_comment`,
`sanitized_sql`. This is not a mandate to prefix every name with its type --
encode the semantic fact a reader could misuse.

Design names against plausible misreading. Before accepting one, invent
realistic wrong readings: Does `filter` retain or remove matches? Does
`clip(text, length)` remove `length` or truncate *to* it? Bytes or characters?
Endpoint included? `truncate(text, max_chars)` closes more alternatives.
Boundary vocabulary carries range semantics: `min_`/`max_` are inclusive limits,
`first`/`last` inclusive endpoints, `begin`/`end` inclusive/exclusive. Booleans
expose their truth condition (`is_`, `has_`, `can_`, `should_`), preferably
without negation.

Name behavior, not circumstance: a flag called `run_locally` that actually
enables logging is misleading; `extra_logging` names the controlled effect, and
an independent `use_local_database` carries the other decision. One vague name
must not fuse orthogonal choices.

Community expectations are part of the contract. An operation named like a cheap
observation must not conceal a linear scan: `compute_mean` warns where
`get_mean` implies a stored value. A precise name narrows interpretation but
does not complete the contract -- malformed input, mutation, and ordering still
belong in types, checks, tests, or interface prose, not in ever-longer names.

Most programming is API design at some scale, and the strongest naming test is
client-first design: write representative, non-running client code *before*
implementing, so identifier names, parameter order, and required context are
tested while the design is cheap to change.

```python
# Implementation-first: exposes internal machinery to every caller
def create_db_record(db_conn, m_id, s_id, start_ts, end_ts, flags=0): ...


# Client-first: written from the caller's task before the implementation exists
class ReservationService:
    def reserve(
        self, *, member_id: str, space_id: str, starts_at: str, ends_at: str
    ) -> dict[str, str]:
        """Reserve a space for a member within the time window."""
        return {
            "member_id": member_id,
            "space_id": space_id,
            "status": "confirmed",
        }


assert (
    ReservationService().reserve(
        member_id="m-42",
        space_id="s-7",
        starts_at="2026-08-02T09:00:00Z",
        ends_at="2026-08-02T10:00:00Z",
    )["status"]
    == "confirmed"
)
```

Use one word for one operation across a boundary -- `fetch`, `load`, and `get`
should not be accidental synonyms with different costs. Reject false cues
(`customer_list` that is not a list) and meaningless distinctions (`accounts1`,
`accounts2`). Let an enclosing class or module supply shared context instead of
repeating a prefix on every member.

## 3. Comments

The useful comment tells the reader something the writer knew that the code does
not reveal cheaply: why measured data favored this structure, why an imperfect
heuristic suffices, why a constant has its exact value, which flaw is
deliberately unhandled, that a call can block and what timeout governs it, what
role a file or difficult region plays in the larger design, and exact behavior
at boundary cases.

Restating a declaration consumes attention without adding information, and a
comment compensating for a weak name should usually become the better name,
because the name reaches every use. But do not turn "comments explain why, not
what" into a ban on explanation: a concise account of a dense expression or
unfamiliar protocol can save real decoding time. The test is whether the comment
materially reduces comprehension time, not its grammatical category.
Empirically, low-level comments that restate statement mechanics actively hinder
comprehension, while high-level functionally descriptive commentary accelerates
it.

An intent comment is stronger than a mechanics comment because it creates a
check against the code: "prices must appear highest-to-lowest" exposes a
traversal in the wrong direction, while "iterates in reverse" stays true even
when the behavior is wrong.

Do not ask prose to maintain a relationship code can express. Derive dependent
constants from one named authority and reserve the comment for the premise:

```python
WORD_BITS = 64
# Allocations are 8-byte aligned, so the low three pointer bits are available for tags.
TAG_BITS = 3
PAYLOAD_BITS = WORD_BITS - TAG_BITS
assert PAYLOAD_BITS == 61
```

Preserve the external fact and margin that make a value reviewable, so
maintainers do not treat a derived number as arbitrary magic:

```python
# The provider rejects duplicates for 15 seconds; two more absorb scheduler jitter.
RETRY_DELAY_SECONDS = 17
```

Interface comments complete the contract: units, ownership, valid ranges,
invariants, side effects, failure behavior, lifecycle. If clients must read the
implementation to discover those promises, information hiding has failed. Write
the interface comment while designing the interface -- difficulty stating a
concise contract is a design signal that the operation mixes responsibilities or
leaves policy ownership unresolved. Precision matters: "count newline bytes"
settles cases "count lines" leaves open, and a small example can specify several
edge cases more economically than abstract prose.

Prefer executable vocabulary when it can carry the policy
(`employee.is_eligible_for_full_benefits()` over a comment translating a flag
test). When you feel the need to comment a block's purpose, first try extracting
a named function so the comment becomes superfluous -- comments as deodorant.
Delete stale history and commented-out code; version control owns those. To
disable code, use an explicit conditional or feature flag, never a prose comment
wrapper, so status stays visible and syntax-checked.

## 4. Control Flow and Expressions

Readable control flow lets the reader proceed mostly top to bottom without
retaining a stack of unresolved conditions, hidden callbacks, or changing
variables.

Put the changing expression on the left of a comparison and the stable reference
on the right. Prefer the positive, simpler, or more conspicuous case first in
`if`/`else`. Deep nesting forces the reader to remember which conditions remain
active; guard clauses complete independent cases and per-item `continue`
completes exclusions, leaving the main path linear:

```python
# Single exit forces nesting and flag tracking
def validate_token_single_exit(token: str | None) -> bool:
    is_valid = False
    if token is not None:
        if len(token) == 32:
            if token.isalnum():
                is_valid = True
    return is_valid


# Early returns close cases permanently
def validate_token(token: str | None) -> bool:
    if token is None or len(token) != 32:
        return False
    return token.isalnum()


assert validate_token("a" * 32)
assert not validate_token(None)
```

The blanket single-exit rule misdirects: judge an exit by the paths and state it
forces the reader to track, not by counting `return` statements. Structure is
likewise not mechanical jump removal -- replacing jumps with boolean state flags
destroys abstraction while satisfying a syntactic rule. When iteration naturally
performs setup, tests a condition in the middle, then executes tail operations,
evaluate the condition at its natural position (`for ... if item == END: break`)
instead of duplicating setup or threading a `has_more` flag. When an operation
can terminate under distinct outcomes (found vs must-insert), return a value
naming what became true rather than setting polling flags.

Account for hidden control flow. Threads, signals, exceptions, callbacks, and
virtual dispatch each buy concurrency, decoupling, recovery, or extension --
their readability cost is that control moves somewhere the text does not show.
Keep the high-level path visible and name callback roles:

```python
# The reader must unpack both control transfers inside one expression:
#   button.on_click(lambda: fetch_prices(lambda rows: render(normalize(rows))))


def render_prices(rows: list) -> None:
    render(normalize(rows))


def refresh_prices() -> None:
    fetch_prices(render_prices)
```

Large expressions consume working memory. An **explaining variable** names one
non-obvious subexpression; a **summary variable** gives a recurring concept a
short handle:

```python
def can_process(user: dict[str, object], system_load: float) -> bool:
    is_admin = user.get("role") == "admin"
    is_eligible = bool(user.get("active")) and not bool(user.get("suspended"))
    is_available = system_load < 0.85
    return is_admin or (is_eligible and is_available)
```

Replace nested negation with the positive formulation. When positive case
enumeration keeps multiplying, formulate the complement: two ranges overlap
unless one ends before the other begins or begins after it ends -- sometimes the
right simplification changes the problem statement rather than splitting the
expression. A ternary suits choosing between simple values and becomes a speed
bump when branches perform real work. Do not cram unrelated statements onto one
line to save vertical space; shared lines create false phrasing that implies a
coupling that does not exist.

## 5. Variables: Scope, Lifetime, Mutation

A variable imposes three costs: how many values the reader must distinguish,
across how much code each must remain understood, and how often its history must
be updated. Remove one-use aliases that add no explanation; consume
intermediates promptly; move definitions to first use; replace control-flow
flags with structured exits; shrink globals and class attributes that behave as
mini-globals. Prefer write-once values so the reader retains one meaning rather
than a timeline -- this does not conflict with adding explaining variables,
whose named concept is cheaper than re-decoding the expression.

Temporary derived state does not belong on an object merely to bridge two
methods:

```python
def normalize_prices(prices: tuple[int, ...]) -> tuple[float, ...]:
    maximum_price = max(prices)
    return tuple(price / maximum_price for price in prices)


assert normalize_prices((2, 4, 8)) == (0.25, 0.5, 1.0)
```

Keep fields only when later operations genuinely need persistent identity or
incremental updates.

Python's mutable default parameter is the classic lifetime trap: defaults
evaluate once at definition time, so a `list` default is shared and mutated
across calls. Default to `None` and build a fresh container in the body:

```python
def add_to_box(item: str, box: list[str] | None = None) -> list[str]:
    if box is None:
        box = []
    box.append(item)
    return box


assert add_to_box("a") is not add_to_box("b")
```

## 6. Decomposition

**Composed Method:** each method reads at one level of abstraction. A high-level
workflow reads as a paragraph of named operations while low-level mechanics stay
behind those names:

```python
def process_payroll(employees: list) -> None:
    for employee in employees:
        if _is_eligible_for_pay(employee):
            _pay_employee(employee)


def _is_eligible_for_pay(employee) -> bool:
    return employee.is_active and not employee.on_leave


def _pay_employee(employee) -> None:
    _record_payment(employee, _calculate_net_pay(employee))
```

"One level" does not mean every line calls another method. Keep a cohesive
linear sequence together when extraction would create single-use helpers that
hide no decision. Extract when a block mixes conceptual levels, duplicates
knowledge, deserves independent testing, or can be named more clearly than read
inline. Discover the composition from working code: get behavior correct as one
direct sequence, then split once the real shape appears; when a decomposition
reads awkwardly, inline everything back and repartition from the visible whole.
Present the advertised operation first, then subordinates in the order the
caller introduces them (the stepdown rule).

Extract **self-contained supporting problems**: spherical distance inside a
location search, file reading inside a parser, URL canonicalization inside
business logic, a wrapper absorbing a third-party API's setup and conversion
mechanics. The caller then reads at its own level and the extracted operation is
independently testable. Extraction has a navigation cost: several one-use
forwarding helpers force jumps without hiding independent concepts.

Keep conceptual boundaries independent of runtime boundaries: a named stage need
not be a call or an allocated collection (generator stages stream once while
preserving the account), and a hot path should be specialized by a compiler or
one measured exception, not by flattening the maintained source.

When helpers would repeat nearly every local as parameters, move the shared
workspace into a short-lived **method object** whose helpers share fields; it is
temporary implementation state, not a domain entity, and earns its class only
when shared locals make ordinary extraction noisy.

A boolean **flag argument** is a smell that a function does two things -- expose
two named operations when call sites pass literals. A boolean parameter is
legitimate when it carries a caller-computed fact
(`set_enabled(membership_is_current)`). Distinguish operands (what the operation
acts on) from options (mode selection): options with a stable default belong in
object state set by a command, so common calls stay short and a new option does
not edit every call site. Output arguments (mutating a passed container to
return results) violate expectations -- return a value or mutate `self`.

Do one cognitive task at a time. A function serving one advertised goal can
still interleave mapping, deciding, and mutating; separate the tasks into
functions or contiguous code paragraphs. Then test the structure by describing
the behavior in plain language: if the description says "hide current, find
next, wrap to first, show next" while the code does identifier arithmetic, the
shape is wrong. If you cannot explain the design coherently, some concept or
responsibility is still undefined. Difficulty is a reason to *start* with prose:
defining terms and protocol bounds before coding performs a domain analysis that
catches missing invariants early.

Minimize parameters: zero or one is easiest; two is natural for ordered pairs;
three or more often signals a missing value object or unfocused responsibility.
Group arguments into a value object only when the group has a name, invariant,
or lifecycle -- an options bag hides the same load.

## 7. The Strongest Simplification Is Less Program

Every maintained line creates testing, review, and coordination cost. The most
readable code is code that need not exist -- by removing work, not compressing
syntax.

Narrow the requirement before optimizing the implementation: a store locator
limited to one region does not need geodesic edge cases; a one-item cache may
capture most benefit without an eviction policy. These are requirement decisions
grounded in actual use, not careless approximation. Delete unused features
despite sunk cost. Know the standard library and ecosystem well enough to reuse
mature tools; for a one-off, a pipeline of existing commands may beat a new
checked-in program. The Bentley/Knuth/McIlroy lesson: deploy the simplest
reusable composition first, measure where time goes, and replace only the
bottleneck stage -- a bespoke structure wins only when measured requirements
repay its development and coupling cost.

The same discipline governs optimization: ignore small efficiencies roughly 97%
of the time -- premature optimization scatters cleverness across non-critical
code -- but do not pass up the measured critical 3%. Intuition about bottlenecks
is unreliable; profile first. Some inner-loop simplifications come from
representation, not control logic: a sentinel appended to a collection removes
the boundary check from every iteration. When low-level optimization is
required, write the clean program first and derive the optimized version,
retaining the original and the rationale alongside it.

"No code" has a contract: removing implementation is correct only after
preserving the job that still needs doing. When a requirement is real -- speed,
coverage, precision, auditability -- make its cost visible and meet it directly.

For every resource bound, state what happens after it is reached and who is
favored. A visible warning does not make a selectively degraded answer valid: a
tally that silently ignores new words once full biases results toward early
input; an exact contract must spill, grow, or fail loudly.

## 8. Objects Are Messages

Alan Kay's definition of OOP names messaging, local retention and protection of
state-process, and extreme late binding -- classes and inheritance are absent.
An object is like a biological cell or a small computer on a network: it owns
its state, interprets requests itself, and collaborates only through its
protocol. The sender expresses an *intent*; the receiver decides *how* to
fulfill it. Wrapping records in classes and renaming field access as getters and
setters is "old style programming with fancier constructs": assignment-centered
code with more expensive syntax.

Message syntax alone is insufficient -- `set_status("processed")` exposes the
same low-level assignment as a public field. Goal-oriented messages let the
receiver enforce its invariant:

```python
from enum import Enum, auto


class OrderStatus(Enum):
    PENDING = auto()
    PROCESSED = auto()


class Order:
    def __init__(self, order_id: str) -> None:
        self._order_id = order_id
        self._status = OrderStatus.PENDING

    def process(self) -> None:
        if self._status is not OrderStatus.PENDING:
            raise ValueError(f"cannot process order in state {self._status}")
        self._status = OrderStatus.PROCESSED


order = Order("123")
order.process()
```

Every caller of a public `status` field can invent a different transition; the
method gives the transition one owner. Even assignment-like syntax can preserve
the distinction when it dispatches to receiver behavior -- a
`SparseArray.__setitem__` that stores its default by deleting the entry lets
callers state the logical goal without learning the storage rule.

**Late binding** means the sender does not select the concrete implementation;
runtime dispatch does. Python's duck typing and `typing.Protocol` support this:
if an object honors the required behavior, the caller need not know its class.
Coupling arises when the sender names or branches on concrete representations.
The uniform-metaphor test (Ingalls): programs should look like what they do -- a
central type switch that opens every representation must change for every new
kind, while a message in the receiver's protocol accepts new implementations
unmodified.

The **Python data model** is messaging formalized: implementing `__len__` and
`__getitem__` makes a class support indexing, slicing, iteration, `in`,
`random.choice`, and `sorted` for free. Protocol conformance plus composition of
an existing container buys more leverage than a bespoke API or inheritance
hierarchy -- and each capability is a contract decision (a read-only deck that
omits `__setitem__` correctly refuses `random.shuffle`).

At every scale the membrane rule is architectural: **the interior of one
component must not become a factor in the computation of the whole.** An object
hides fields, a module hides a design decision, a service hides storage behind a
versioned contract. Stable protocols let a component change representation,
location, or implementation while collaboration survives; a successful complex
system grows while operating and eventually replaces all of its original parts.
Across a public remote boundary the freedom to refactor iteratively
disappears -- callers are machine clients you cannot recompile -- so
continuation semantics like pagination tokens must be designed into the initial
contract, and clients must terminate on `next_page_token is None`, never on a
short page.

### ADTs and Objects Are Complementary

Two abstraction traditions share the word `class`. An **abstract data type**
(Liskov) has one hidden representation per implementation; operations may
inspect several values' representations at once (an efficient sorted-list
`union` traverses both hidden lists), clients know only the characterizing
operations, and proofs stay local. An **object** (Kay, Cook) is procedural
abstraction: it interacts with other objects only through their public
protocols -- Cook calls the boundary *autognostic* -- so independently authored
implementations (finite sets, infinite sets, lazy unions) can coexist behind one
interface.

The difference is the Expression Problem: ADTs make new *operations* easy and
new representations hard; objects make new *representations* easy and new
operations hard. Choose per abstraction: use ADT style for one protected
representation family with cross-value operations (numbers, money, parsers,
optimized collections); use object style when implementations must be introduced
independently and interoperate (devices, handlers, policies, adapters, plugins).
Open ecosystems -- GUI toolkits, servers, plugin frameworks -- repeatedly
require independently produced extensions to collaborate through a procedural
protocol with dynamic dispatch; that pressure, not fashion, is why object-like
boundaries reappear. Closed value families and pure transformations still favor
ADTs and functions. In Python the syntax is identical; the design boundary is
which extension axis matters and whether cross-value representation access is a
feature or a leak.

## 9. Information Hiding and Module Depth

Parnas: a module is characterized by a design decision it hides from all others;
its interface reveals as little as possible. Do not decompose by flowchart or
execution order -- **temporal decomposition** (separate reader and writer
modules because they run at different times) leaks the shared file format across
the boundary. Group by knowledge: one document-store module owns the format and
offers both `load` and `save`. A module is a responsibility assignment, not a
language construct; runtime sequence does not determine ownership. An interface
should also promise no more than clients need -- promising iteration order when
clients need "all elements" rules out lazy and parallel implementations for no
benefit.

The payoff is locality: a client needs the specification, not the
representation; correctness is argued from a compact contract; representations
can be replaced module by module. This permits staging: ship a simple correct
implementation behind a stable abstraction, measure, replace. Top-down
refinement of one algorithm is fine, but it is an unstable *architecture*:
systems retain no durable top function, and functions vary faster than the
object types they manipulate. Ask first what kinds of objects the system
manipulates; services then come and go over stable types.

Ousterhout's depth metric: a **deep module** has a simple interface hiding
substantial complexity (Unix `open`/`read`/`write`); a **shallow module** has an
interface nearly as complex as its implementation, giving no leverage.
Getter/setter pairs are the canonical shallow driver: they expose field types
and storage to every call site, so a representation change ripples everywhere.
The acid test of encapsulation: can the internal representation be completely
replaced without touching client code? (Exception: procedural boundary layers --
OS APIs, drivers, vendor SDKs -- must expose field-oriented access because their
authors cannot predict callers; isolate them behind deep adapters.)

```python
# Shallow: callers extract data, decide, and mutate externally
class AccountAccessor:
    def __init__(self, balance_cents: int) -> None:
        self._balance_cents = balance_cents

    def get_balance_cents(self) -> int:
        return self._balance_cents

    def set_balance_cents(self, cents: int) -> None:
        self._balance_cents = cents


# Deep: the interface is simple; storage, validation, and policy stay inside
class Account:
    def __init__(self, balance_cents: int) -> None:
        self._balance_cents = balance_cents

    def withdraw(self, amount_cents: int) -> None:
        if amount_cents <= 0:
            raise ValueError("withdrawal must be positive")
        if amount_cents > self._balance_cents:
            raise ValueError("insufficient funds")
        self._balance_cents -= amount_cents


account = Account(1000)
account.withdraw(400)
```

Pull complexity downward: one implementer handling a hard case once beats many
callers handling it inconsistently. Give common cases defaults, absorb standard
boundary conditions, and expose configuration only for genuinely different
policy -- without silencing failures the caller must decide about. Depth is a
ratio, not a line count: many tiny classes can produce *classitis*, where each
interface adds navigation while hiding almost nothing, and a pass-through method
with the same signature as its delegate is suspect unless the boundary protects
a contract or replaceable dependency. A somewhat general operation
(`insert(position, text)`/`delete(start, end)`) is often deeper than a set of
use-case-shaped methods -- generalize the stable capability, not hypothetical
features. Python's `_private` convention communicates the boundary without
enforcing it ("consenting adults"): reach past it and you own the breakage; do
not widen production access to simplify a test.

### Single Responsibility

SRP is not "do one thing"; it is "gather what changes for the same reasons,
separate what changes for different reasons." A
**responsibility is an axis of change**, and the test is: which actor or
business constituency can request this code to change? An `Employee` with
`calculate_pay()` (finance), `report_hours()` (operations), and `save()`
(persistence) serves three actors; a change for one risks the others, so
separate them. Count independent change authorities, not methods: a long class
serving one tightly coupled function is fine; a short class serving two actors
is not. A cheap litmus test first: state the class's purpose in one sentence
without *and*, *or*, or *but*.

Apparent cohesion can hide two axes: `dial`/`hangup`/`send`/`receive` all
describe a modem, but connection management and data transfer change for
different reasons -- segregate the client-facing roles (`Connection`,
`DataChannel` protocols) even when hardware forces one concrete object to
implement both; only the composition root knows the object plays both parts. SRP
is Parnas viewed through organizational causality: hide each volatile decision
behind the module owned by the actor who changes it. The diagnostic voice test:
"Please, Mr. Gear, what is your tire size?" -- a question that sounds wrong
addressed to the class names a misplaced responsibility.

## 10. Coupling Is Managed, Not Eliminated: Connascence

Collaborating code must agree about something. Two elements are **connascent**
when changing one requires changing the other to preserve correctness.
Encapsulation concentrates connascence: keep strong forms inside one boundary,
and let only weak forms cross it.

Static (visible) forms, roughly weakest first: **name** (callers use
`calculate`), **type**, **meaning** (magic values -- `status == 2` means
shipped), **position** (argument order), **algorithm** (both sides must hash the
same way). Dynamic (invisible) forms are stronger: **execution** (init before
use), **timing**, **value** (several values must co-vary), **identity** (must be
the very same instance). The taxonomy subsumes familiar smells -- magic numbers
are connascence of meaning, long positional lists are position, duplicated
validation is algorithm -- and gives reviews a precise vocabulary.

Two rules: **locality** -- as distance increases, use weaker, more explicit
forms (positional arguments fine for an adjacent private helper, named fields
and versions across a public API); and **degree** -- as more elements
participate, weaken or localize the agreement. Typical conversions: meaning ->
enum or value type; position -> keyword-only parameters; algorithm -> one
authoritative implementation; execution order -> complete immutable
construction; value -> one named authority; identity -> explicit injection from
a composition root.

```python
def create_reservation(
    *,
    user_id: int,
    spot_id: int,
    start: str,
    end: str,
    is_premium: bool = False,
) -> dict:
    return {"user_id": user_id, "spot_id": spot_id}
```

The refactoring does not remove coupling -- callers still agree on names -- it
removes order and makes insertion safe. Do not reflexively weaken every local
agreement; strong connascence is exactly what an encapsulation boundary is for.

The meaning-to-name conversion in code -- the shared interpretation moves from
folklore into the enum's vocabulary:

```python
from enum import Enum


class Role(Enum):
    MEMBER = 0
    ADMIN = 2


def promote_bad(role_code: int) -> bool:
    return (
        role_code == 2
    )  # connascence of meaning: every caller knows 2 means admin


def promote(role: Role) -> bool:
    return role is Role.ADMIN


assert promote_bad(2) and promote(Role.ADMIN)
assert not promote(Role.MEMBER)
```

## 11. Responsibilities and Collaboration

Responsibility-Driven Design shifts the question from "what data does this
object hold?" to "what obligations does it fulfill?" An object implements roles;
a role is a cohesive set of responsibilities (obligations to know, do, or
decide); a contract names what clients may request and what the supplier owes.
State responsibilities with strong domain verbs (calculate, reserve, authorize);
weak verbs (process, manage, handle) conceal several obligations. Move through
three perspectives in order -- conceptual (why the role exists), specification
(what clients may ask), implementation (what fulfills it) -- so the current
representation does not masquerade as the concept, and so business policy is
named in the application's vocabulary rather than a vendor SDK's.

Do not underline nouns to find classes: grammar reflects writing style, not
conceptual structure. Look for repeated domain terms, assumed concepts, and
repeatedly passed data; reject candidates that are actions in disguise or bags
of passive fields whose operations live elsewhere.

**CRC** (candidate, responsibilities, collaborators) is a design conversation:
walk a concrete scenario, passing each decision to the card that has the
required knowledge. One card that never delegates is a god object; low-level
data passed through a chain means fragmented responsibility; an unowned decision
is a hole. Cards are disposable -- the value is the collaboration story,
preserved afterward in code and tests.

Classify collaborators by relationship at construction time: **dependencies**
(services the object cannot work without) belong in the constructor;
**notifications** (peers informed when something happened) are registered after
construction and optional; **adjusters** (policy tuners) have defaults. A
constructor demanding listeners alongside real dependencies asks every caller
and test for collaborators the object could run without.

```python
from typing import Protocol


class Auction(Protocol):
    def bid(self, amount: int) -> None: ...


class AuctionSniper:
    def __init__(
        self, auction: Auction
    ) -> None:  # dependency: cannot bid without it
        self._auction = auction
        self._listeners: list = []  # notifications: optional, attached later

    def add_listener(self, listener) -> None:
        self._listeners.append(listener)

    def current_price(self, price: int) -> None:
        self._auction.bid(price + 10)
        for listener in self._listeners:
            listener.state_changed(price)


class RecordingAuction:
    def __init__(self) -> None:
        self.bids: list[int] = []

    def bid(self, amount: int) -> None:
        self.bids.append(amount)


solo = RecordingAuction()
AuctionSniper(solo).current_price(
    100
)  # the dependency alone suffices to function
assert solo.bids == [110]
```

**Control style:** centralized control turns collaborators into data bags; fully
dispersed control yields message chains where no object explains the use case.
Prefer **delegated control**: a coordinator receives an event and sends a few
high-level messages to smart collaborators, keeping decisions with the
information owners. Mediator names this when the volatile responsibility is peer
communication itself -- but keep rules intrinsic to a colleague on that
colleague, or the mediator becomes the god object.

**Choose the model honestly.** For simple logic, a Transaction Script (procedure
per use case over plain records) is direct and cheap. An **anemic domain model**
is the expensive middle: classes with domain names, ORM mapping, and accessors
while services perform every rule -- paying for an object graph while every
caller can bypass the business contract. If rules justify entities, put rules
intrinsic to valid state on the entities; keep application services thin but
real (load, transact, invoke domain behavior, persist, coordinate). Layering
separates kinds of responsibility; it does not evacuate behavior from the
domain.

```python
class TimesheetRecord:  # anemic: any caller can derive a different total from the fields
    def __init__(self, hours: int, rate_cents: int) -> None:
        self.hours = hours
        self.rate_cents = rate_cents


class Timesheet:  # the pay rule lives beside the state and invariant it constrains
    def __init__(self, hours: int, rate_cents: int) -> None:
        if hours < 0 or rate_cents < 0:
            raise ValueError("hours and rate must be nonnegative")
        self._hours = hours
        self._rate_cents = rate_cents

    def pay_cents(self) -> int:
        return self._hours * self._rate_cents


assert Timesheet(40, 2000).pay_cents() == 80_000
```

**Trust regions:** interfacers at an untrusted boundary parse and validate once;
interior objects receive domain values and rely on contracts instead of
re-validating. Design failure collaborations too: translate low-level failures
at the boundary that owns the vocabulary, preserving the cause
(`raise InventoryUnavailable(...) from error`), and catch only where a real
retry, compensation, or fallback exists -- "close to the problem" means close to
where a meaningful decision can be made. Forcing intermediate layers to know
vendor exception types couples policy to infrastructure and forces signature
churn for every new failure mode.

## 12. Tell, Don't Ask -- and When to Ask

The smell is **get-decide-set**: a caller extracts state, applies the object's
own rule, and writes the result back. Every such caller must remember the rule,
and forgetting it at one mutation site silently breaks the invariant.

```python
# Ask: the caller owns the supplier's rule
#   if user.get_balance() >= price:
#       user.set_balance(user.get_balance() - price)

# Tell: the object owns its rule
#   user.purchase(item, price)
```

The underlying principle is co-location: data and the behavior that manipulates
it change together and belong in one component. But do not become a
getter-eradicator. Objects legitimately collaborate by providing information:
immutable values, read models at reporting boundaries, transformation objects
that exist to be asked, and **responsible queries** that name the rule
(`reservation.is_cancelable`) rather than exporting ingredients
(`reservation.status == "active" and reservation.ends_at > now()`). Ask freely
when the supplier's job is answering questions, when the decision genuinely
belongs to the caller, or when telling would force the supplier to know
presentation or layering that is not its business. The change-impact test: could
the object swap storage for computation without changing clients? If not, the
query exposes an implementation decision.

**Uniform access** (Meyer): notation must not reveal whether a result is stored
or computed. Python's plain attribute can later become `@property` without
client edits -- which is why reflexive Java-style getters add nothing here.

**Command-query separation:** a command changes state; a query answers without
externally visible state change (internal memoization is fine if no observation
differs). Queries are then safe in assertions, logs, and tests. Atomic
operations (`pop`, create-and-return-id) legitimately combine both; treat strict
CQS as the default and make command-results deliberate. Never hide an external
side effect behind a field-shaped mutation -- `order.status = "submitted"` that
secretly charges a card lies about latency and failure modes; an explicit
`submit(payment_token)` names them.

**Law of Demeter:** a method should send messages only to `self`, its
parameters, objects it creates, and its direct components. The paperboy does not
reach into `customer.get_wallet()`; `customer.pay(amount)` lets payment
structure change behind one contract. The rule buys change localization: a
conforming method is readable from its neighbors' signatures alone. It is a
coupling heuristic, not a dot-count law -- fluent chains on one abstraction and
navigation across pure **data structures** (`user_dto.address.city`) do not
violate it, because a DTO exposes fields with no invariant to bypass. A short
path can still leak: a message that merely mirrors the component's field name
couples callers to representation; give the component a stable operation. Repair
violations by **pushing** the operation to the state's owner or **lifting** a
meaningful operation onto the intermediate. A middleman that protects no
decision is the opposite smell -- remove delegation that only renames stable
public structure.

```python
class Wallet:
    def __init__(self, cents: int) -> None:
        self.cents = cents


class Customer:
    def __init__(self, wallet: Wallet) -> None:
        self._wallet = wallet

    def pay(self, amount_cents: int) -> None:
        if self._wallet.cents < amount_cents:
            raise ValueError("insufficient funds")
        self._wallet.cents -= amount_cents


def collect_payment_reaching(customer: Customer, amount_cents: int) -> None:
    wallet = customer._wallet  # knows the customer has a wallet...
    wallet.cents -= amount_cents  # ...and that wallets hold raw cents


def collect_payment(customer: Customer, amount_cents: int) -> None:
    customer.pay(
        amount_cents
    )  # payment structure can change behind one contract


customer = Customer(Wallet(500))
collect_payment(customer, 200)
assert customer._wallet.cents == 300
```

## 13. Inheritance and Composition

"Favor object composition over class inheritance" is a default, not a
prohibition. Inheritance couples identity, public contract, implementation, and
lifecycle in one package -- right for a genuine behavioral subtype, too rigid
for borrowing code or combining features. It also trades reading for writing
convenience: a reader meeting `self.threshold` must search the MRO for its
owner, while composition names the collaborator at the call site.

Subclassing serves three distinct purposes; name which one is intended:

1. **Implementation inheritance** -- reusing state or helpers. Strongest
   coupling for the weakest reason; prefer composition. Specification and
   encapsulation supply OO's power; subclassing is just one construction
   mechanism. Hiding a `list` as a private field and forwarding three methods
   leaks nothing; subclassing `list` to build a set inherits `append`, indexing,
   and duplicate semantics that must be disabled or contradicted.
2. **Interface conformance** -- declaring a role. `Protocol` gives structural
   conformance; an ABC adds nominal identity and shared runtime machinery when
   those are part of the contract.
3. **Behavioral specialization** -- a subtype preserving the base's complete
   observable contract. Valid only when demonstrated from client-observable
   behavior, never asserted from a real-world taxonomy.

**Subclass** is a language relationship; **subtype** is semantic
substitutability. Either can exist without the other. A class designed for
inheritance has a second contract: subclasses depend on protected details and on
which overridable methods call which others (the fragile-base problem -- a base
`update()` that internally calls overridable `add()` makes a counting subclass
count twice). Document that self-use, publish the subclass-facing hooks, or mark
the class final.

Code-sharing hierarchies explode combinatorially under independent variation
axes: `FilteredFileLogger`, `UnfilteredSocketLogger`... each new axis multiplies
subclasses. First run commonality/variability analysis: name what every case is
an instance of, then each way members vary. An analysis matrix (rule families x
countries) exposes rows as independent Strategies -- do not collapse the columns
back into one `CountryPolicy` hierarchy. Then compose:

```python
from typing import Protocol


class LogWriter(Protocol):
    def write(self, message: str) -> None: ...


class Logger:
    def __init__(self, writer: LogWriter) -> None:
        self._writer = writer

    def log(self, message: str) -> None:
        self._writer.write(message)


class FilteredLogger:  # decorator: wraps any logger, adds one concern
    def __init__(self, logger, blocked_word: str) -> None:
        self._logger, self._blocked = logger, blocked_word

    def log(self, message: str) -> None:
        if self._blocked not in message:
            self._logger.log(message)
```

Writers and filters now vary independently, assembled at runtime. Do not spend
the subtype relation on representation choice either:
`ExtendedMatrix(SparseMatrix)` silently turns "an extended matrix is a matrix"
into "...is a *sparse* matrix"; compose an `EntryStore` instead so semantic
refinement and storage vary separately (the Bridge pressure). Static class
diagrams do not reveal runtime topology: composition connects the same types in
different orders and shares collaborators; state lifecycle and ownership in the
contract and composition root.

**Tripwires** deserving justification: a base that names or type-checks a
subclass; a subclass reaching into protected base state; a concrete override
that no-ops or raises `NotImplementedError`; classes for runtime states
(`ActiveOrder`/`CanceledOrder`) when one entity must change state with stable
identity; a subclass for one named instance; a base instantiated alongside
meaningful subclasses (concrete classes should be leaves); tagged classes whose
fields are valid only for some tag values; a constructor calling an overridable
method (dispatch reaches the subclass before its initialization); multiple
inheritance combining implementation and mutable state.

Cooperative multiple inheritance is a formal protocol: `super()` dispatches to
the next class in the *instance's* C3 MRO, not the lexical parent; every
participant calls `super()` exactly once with a compatible signature (or
consumes keyword-only args and forwards `**kwargs`); a documented root
terminates methods `object` lacks; assert any MRO ordering behavior depends on.
Hard-coding `Base.method(self, ...)` skips classes a later subtype inserts.
Surviving mixins add one focused behavior, hold little state, and name
themselves (`LoggableMixin`). Prefer explicit composition unless independently
insertable roles repay that discipline. Subclassing built-in C types is a
separate trap: `dict.__init__` and `dict.update` bypass an overridden
`__setitem__`; subclass `collections.UserDict`/`UserList`/`UserString` to
intercept reliably.

Both facts in miniature -- `super()` reaches the next class in the MRO, not the
lexical parent, and built-in internals bypass overrides:

```python
class Root:
    def describe(self) -> list[str]:
        return []


class Shape(Root):
    def describe(self) -> list[str]:
        return ["shape", *super().describe()]


class Colored(Root):
    def describe(self) -> list[str]:
        return ["colored", *super().describe()]


class ColoredShape(Shape, Colored):
    pass


# Shape's lexical base is Root, but in this MRO super() reaches Colored:
assert ColoredShape().describe() == ["shape", "colored"]

from collections import UserDict


class DoppelDict(dict):
    def __setitem__(self, key, value):
        super().__setitem__(key, [value, value])


class DoppelDict2(UserDict):
    def __setitem__(self, key, value):
        super().__setitem__(key, [value, value])


assert DoppelDict(one=1) == {"one": 1}  # dict.__init__ bypassed __setitem__
assert DoppelDict2(one=1) == {"one": [1, 1]}  # UserDict routes through it
```

Containment encodes ownership. Enforce a semantic constraint in the deepest
class the domain permits -- an `Engine` validates its own cylinder count -- not
in one assembler, which guards only one construction path. A part should not
hold a back-reference to its container for convenience.

### Open-Closed and Strategic Closure

OCP: changed requirements should produce new code extending stable modules, not
edits propagating through dependents. Abstraction resolves it --
`draw_all(shapes)` iterating a `Shape` protocol is closed against new variants,
while a central type switch (and its copies across every operation) must be
edited for each one. Meyer's **Single Choice**: exactly one module knows the
exhaustive list of alternatives. Closure is never universal: pick the change
axes with evidence they will vary, close those, and consciously leave the rest
open. Speculative flexibility around every line creates an abstraction more
complex than the program it protects. An abstraction can still enumerate its
siblings -- an ordering rule where each shape names the others reopens the
family; a data-driven order table closes it again with the table as the one open
point.

The familiar prohibitions -- no public fields, no globals, no runtime type
tests -- are conditional on lost closure. Public mutable attributes open every
client to every other client's writes; a time-of-day value with no invariant is
bad style but not bad design. A read-only global with few dependents (e.g.
`sys.stdout`) can be fine; a writable global opens every reader to every writer.
An `isinstance` chain that must grow with the family violates OCP; an
`isinstance` that selects the one fixed type an operation is about does not.

## 14. Behavioral Subtyping and Protocols

**LSP:** if S is a subtype of T, T's objects may be replaced with S's without
altering any desirable property of the program. A replacement may not strengthen
preconditions, weaken postconditions, violate invariants, break declared history
properties, or introduce excluded failures. "Is-a" is defined by clients, not
taxonomy: a mutable `Square(Rectangle)` whose setters keep width == height is
internally consistent yet breaks every client entitled to assume `set_height`
leaves width alone -- the client's provable expectations, not the geometry,
decide. A `Penguin` overriding `fly()` to raise is the same failure. The symptom
of a surviving violation is an `isinstance` chain special-casing subtypes in
clients; that is a latent OCP violation -- repair the contract or split the
hierarchy into siblings under the weaker protocol both honestly satisfy (a
`PersistentSet` accepting only persistent objects is not a substitutable `Set`;
both can implement `Membership`). Do not police it with conventions ("only use
it in module X") -- a social rule cannot make an invalid subtype valid; encode
the restriction in types so the checker rejects the call site.

```python
class Rectangle:
    def __init__(self) -> None:
        self._width = 0
        self._height = 0

    def set_width(self, width: int) -> None:
        self._width = width

    def set_height(self, height: int) -> None:
        self._height = height

    @property
    def area(self) -> int:
        return self._width * self._height


class Square(Rectangle):
    """Internally consistent -- and not a behavioral rectangle."""

    def set_width(self, width: int) -> None:
        self._width = self._height = width

    def set_height(self, height: int) -> None:
        self._width = self._height = height


def resize_for_banner(rectangle: Rectangle) -> None:
    rectangle.set_width(5)
    rectangle.set_height(4)
    assert rectangle.area == 20  # a postcondition rectangle clients rely on


resize_for_banner(Rectangle())
try:
    resize_for_banner(Square())
except AssertionError:
    pass  # self-consistent throughout, still breaks the client's proof
else:
    raise AssertionError("square unexpectedly satisfied the banner client")
```

Signatures are necessary but insufficient (a stack and queue both expose
`put`/`get`). The full relation: arguments contravariant, results covariant, no
new exception categories, postconditions and frame conditions at least as
strong, every legal subtype state maps to a legal supertype state under an
explicit **abstraction function**, and history properties preserved under
aliasing -- extra subtype methods are part of the contract because a
supertype-typed alias observes their effects. A `ResettableCounter` has every
`MonotonicCounter` method yet lets another alias watch the value decrease. The
constructive test for an extra mutator: explain it as a program composed of
inherited methods reaching the same abstract state. Mutability per se is not
disqualifying -- only mutation observable through the supertype contract. Design
families around honest variation: a bag whose `get` returns "some element"
admits stacks and queues; one that promises a fixed bound cannot admit resizable
bags; fixed-bound bags of different capacities are siblings, not a hierarchy,
because a `put` legal for the large bag fails on the small one. When two useful
types are not subtypes, introduce the weaker shared supertype instead of forcing
the hierarchy.

**Protocols (PEP 544)** implement structural grouping: the *consumer* defines
the interface it requires; implementations need not import it.

```python
from typing import Protocol


class Notifier(Protocol):
    def notify(self, message: str) -> None: ...


class BillingService:
    def __init__(self, notifier: Notifier) -> None:
        self._notifier = notifier

    def charge(self, amount_cents: int) -> None:
        self._notifier.notify(f"charged {amount_cents}")


class SMSNotifier:  # knows nothing about Notifier
    def __init__(self) -> None:
        self.sent: list[str] = []

    def notify(self, message: str) -> None:
        self.sent.append(message)


sms = SMSNotifier()
BillingService(sms).charge(100)
assert sms.sent == ["charged 100"]
```

Name implementations for what distinguishes them (`SMSNotifier`), never
`NotifierImpl` -- the suffix states what every implementation already is.
Protocols check shape; behavioral promises still need shared contract tests run
against every implementation. Python's four interface modes: duck typing
(runtime structural), ABC/goose typing (runtime nominal, `isinstance` on a
capability), declared hierarchy (static nominal), and `Protocol` (static
structural). Start with duck typing locally; add a Protocol when static
consumers benefit; use an ABC for runtime identity or skeletal mixin behavior
implemented purely in terms of abstract primitives; use concrete inheritance
only when implementation and lifecycle truly belong to the family. Prefer the
operation to the type check when the next line needs the behavior -- a legacy
`__getitem__` object is iterable but not an `Iterable` instance, and a tuple
registers `Hashable` while `hash(([1],))` fails.

**Discover the duck behind a type case:** a sender branching
`isinstance(p, Mechanic): p.prepare_bicycles(...)` /
`isinstance(p, Coordinator): p.buy_food(...)` depends on every variant's name
and interface. Ask what the sender wants and define one message
(`prepare_trip(trip)`) each variant answers; adding a variant then edits
nothing. Leave type checks that guard stable core types or classify external
input at a boundary.

Operator dunders have their own protocol: return `NotImplemented` (do not raise)
for an unsupported operand *type* so Python can try the reflected method; raise
for an invalid *value* of a supported type (shape-mismatched matrices), or the
real error surfaces as a confusing `TypeError`. Infix operators return new
values; only augmented assignment (`__iadd__`) may mutate, and it must
`return self`. Both-decline equality silently falls back to identity, so state
cross-type equality policy explicitly.

**Interface segregation:** clients must not depend on methods they do not use,
because dependency runs both ways -- one client's new requirement alters the
shared interface and forces unrelated clients to recompile, retest, redeploy.
Segregate by client category, not per caller: deposit, withdrawal, and transfer
transactions each get the role they use, while one concrete `ConsoleUI`
implements all three -- segregation applies to contracts, not objects. Do not
add `timed_out()` to a universal `Door` base because one derivative needs it;
interface pollution and refused bequest are the same failure from two sides.
Pass the roles a function uses as separate parameters even when one object
currently plays both -- a broad parameter makes the function depend on every
operation the broad type declares. Do not undo segregation with a convenience
bundle or a module re-exporting every role. Declaring the same operation in two
client-owned roles is not duplication; each role stays free to diverge. Grow a
deployed contract by adding a narrow role clients opt into, not by widening the
role every existing implementation must re-satisfy.

## 15. Design by Contract and Failure

Every routine is an agreement: **preconditions** the client must establish (a
violation is a client defect), **postconditions** the supplier guarantees (a
violation is a supplier defect), and **class invariants** established by
construction and restored by every public operation -- an invariant constrains
observable states, not every intermediate instruction. A missing precondition
means `True`. Contracts double as documentation: give each obligation one
authoritative home.

Contracts are not input validation. Redundant checks at every layer make both
parties responsible for the same fact and obscure whose defect a failure is. The
decision test: if violating a condition is a *supported input*, remove it from
the precondition and handle it in the body; if it means a caller defect, keep
the precondition and do not return a plausible value anyway. Assertions describe
correct executions; expected-invalid user, wire, and vendor input belongs in
ordinary control flow at the untrusted boundary -- validated once, after which
internal failures indicate defects (the trust-region rule). Contract expressions
must be side-effect-free queries, which is another argument for CQS.

```python
class Stack[T]:
    def __init__(self) -> None:
        self._items: list[T] = []

    @property
    def is_empty(self) -> bool:
        return not self._items

    def push(self, item: T) -> None:
        self._items.append(item)

    def pop(self) -> T:
        assert (
            not self.is_empty
        )  # precondition: an empty pop is a caller defect
        return self._items.pop()


stack: Stack[int] = Stack()
stack.push(7)
assert stack.pop() == 7
```

Contract strength is a design choice: a **demanding** supplier (strong
precondition) simplifies its implementation; a **tolerant** one absorbs more
policy. Repeated identical client checks mean the supplier should absorb the
standard case; genuinely different client responses mean the clients own the
decision -- a stack cannot know what an empty `pop` should mean. When
applicability is cheap to test, publish a precondition (a priori); when it is
expensive or unstable, make the attempt the test and expose status queries (a
posteriori). Dangerous tolerant contracts need explicit friction: an empty purge
filter matching all records requires `force=True`; a `validate_only=True` dry
run must be strictly side-effect-free while returning the same errors as real
execution.

**Define errors out of existence** when callers genuinely do not need the
distinction: `set.discard`, slicing past the end,
`Path.unlink(missing_ok=True)`. Do not use it to lie -- returning an empty
result for a failed query makes failure indistinguishable from valid emptiness.
After an exception there are two honest paths: restore a valid state and retry a
*different* strategy, or restore the invariant and propagate. Catching and
returning a plausible value is not recovery. Exceptions beat error codes because
they separate failure propagation from the normal path; translate low-level
exceptions into domain exceptions at boundaries (preserving the cause) so
intermediate layers never learn vendor vocabulary. A **Null Object** (a
`NullUser` answering `can_access -> False`) preserves normal flow only when
absence is an ordinary domain state and the replacement honors the full
contract -- an explicit-but-unknown user must still fail. For ambiguous remote
failures, deduplicate with a client-generated request id and replay the
*cached original response*, not a fresh execution or current read.

Boundary translation preserves the cause without pretending to recover:

```python
class VendorTimeout(Exception):
    pass


class InventoryUnavailable(RuntimeError):
    pass


class VendorInventory:
    def reserve(self, sku: str) -> None:
        try:
            self._client_reserve(sku)
        except VendorTimeout as error:
            raise InventoryUnavailable(f"could not reserve {sku!r}") from error

    def _client_reserve(self, sku: str) -> None:
        raise VendorTimeout()


try:
    VendorInventory().reserve("SKU-1")
except InventoryUnavailable as error:
    assert isinstance(error.__cause__, VendorTimeout)
```

Under subtyping the override is a subcontract: it may weaken the precondition
(accept more) and strengthen the postcondition (promise more), never the
reverse, and must preserve inherited invariants and history properties.
Descendant preconditions join by disjunction, postconditions by conjunction.
Even a weakened precondition can be invalid if the extra calls it admits break a
history guarantee clients inferred -- a window whose `move` required positive
deltas promised "only moves northeast"; a subtype accepting any delta destroys
that proof.

## 16. Method and Class Craft

Programs should be flexible only in the ways they actually change. Simplicity,
clear communication, and tests preserve more options than speculative
interfaces, factories, and configuration layers installed ahead of demand --
every abstraction carries immediate learning and navigation cost while
requirements evolve unpredictably.

Name methods for *what* they accomplish, not *how*: `dequeue()`, not
`shift_pointers_and_return_head()`. Names should carry facts that would
otherwise live outside the function -- `flagged_cells(game_board)` beats
`get_them(the_list)` because it replaces an encoded shape and magic value with
searchable vocabulary. A name must also reveal hidden effects: a query-shaped
`password_matches` that secretly opens a session should become
`authenticate(...) -> Session`. Files are reading paths: caller above callee,
related declarations dense, blank lines as paragraph breaks, formatter-stable
layout over hand alignment.

Strict constraints work as tripwires, not laws: ~100-line classes, ~5-line
methods, <=4 parameters, one object per controller-to-view handoff. Each number
proxies a design question (a fifth parameter may be a missing value object;
several view-exposed objects may be a missing page facade). The method budget's
payoff is the extraction it forces -- each branch body becomes a named helper,
so the method reads as intentions and a policy change visits one small place.
**Rule zero:** break any limit for a stated reason that survives review; the
goal is a design conversation, not numeric compliance. Heuristics intentionally
conflict ("model the real world" loses to "no god objects"); design is choosing
which pressure governs.

Cohesion diagnostics stronger than size: a **behavioral god class** decides
everything while collaborators expose data (suspect `Manager`, `Driver`,
`System` names) -- the cure is distributing intelligence to the information
owners, horizontally and vertically (the lot asks its zones; a zone asks its
spots), so the manager disappears rather than shrinks. A **data god class** is
mostly accessors while distant managers do its work. Methods using disjoint
field subsets are separate classes sharing a file. A verb-named class with one
method and no lifecycle is a function. Splitting can raise line count while
dropping cognitive load. Conversely, never split a class whose methods jointly
preserve one invariant just to improve a metric.

Domain collections deserve contracts: subclassing `list` publishes `clear`,
positional insertion, and duplicates whether or not the domain allows them;
contain the collection and expose the domain protocol (`Library.add` enforcing
ISBN uniqueness). Expose the least specific collection protocol clients may rely
on (`Iterable` promises one pass; `Sequence` adds order and indexing). Make
paired lifecycle actions structural with context managers -- cleanup in
`finally`, because a body exception skips any close written after a bare
`yield`; and never rely on `__del__` timing for resource correctness. Give
`__repr__` concise diagnostic identity, distinct from `__str__` (end users) and
serialization (other programs) -- three contracts that change for different
reasons.

```python
from collections.abc import Iterator
from contextlib import contextmanager


class Port:
    is_open = False


@contextmanager
def opened(port: Port) -> Iterator[Port]:
    port.is_open = True
    try:
        yield port
    finally:
        port.is_open = False  # without finally, a body exception leaks the port


port = Port()
try:
    with opened(port):
        raise ValueError("failure mid-request")
except ValueError:
    pass
assert not port.is_open
```

## 17. State: Ownership, Values, and Python Machinery

Partition state into small namespaces with limited access; group what shares one
computation and lifetime, separate what changes for different reasons. Decide
once whether a class is a mutable entity or an immutable value and hold it for
every method: a "mostly immutable" class whose value-shaped methods invite
sharing while one mutating method breaks every alias is the worst of both. Value
objects need genuinely immutable fields -- `@dataclass(frozen=True)` blocks
reassignment but not mutation of a `list` field, so a frozen value with mutable
members is a false guarantee.

Alias discipline follows Python's binding model: assignment binds names to
objects, every alias sees every mutation, a shallow copy shares nested values,
and a parameter rebinding cannot replace the caller's binding though it can
mutate the shared object. Copy caller-owned mutable inputs before retaining them
unless the contract transfers ownership. `==` compares values; reserve `is` for
`None` and sentinels. Prefer declared **common state** over a name-to-value map
(which sells the schema for flexibility); a cluster of optional fields that
appear together is a missing helper object, not variable state. Initialize
eagerly: lazy initialization advertises expense and leaves a half-built object
every access must guard -- reserve it for measured cost. State a domain object's
truth semantics rather than inheriting them from `__len__`.

Let class machinery earn its place: `@classmethod` is primarily an alternative
constructor returning `cls(...)`; prefer a module function to `@staticmethod`
namespacing; start public values as plain attributes and add `@property` when
interception is actually needed; `__slots__` is a measured optimization, not a
style; `__eq__` and `__hash__` must derive from the same fields or equal objects
land in different hash buckets. Reflective dispatch
(`getattr(self, f"_step_{name}")()`) hides the call from search -- prefer an
explicit dict of callables when the mapping should stay visible.

The dunder machinery has sharp edges worth memorizing. Implicit operations
resolve special methods on the *type*, ignoring instance attributes --
`w.__len__ = lambda: 99` does not change `len(w)`, and intercepting class-level
assignment requires a metaclass. `__getattr__` fires only on failed lookup, so a
virtual attribute needs a paired `__setattr__` or assignment silently shadows
it. A descriptor must store per-instance state in `instance.__dict__` via
`__set_name__`, never on the descriptor (a class attribute shared by all
instances); only a data descriptor (with `__set__`) can be read-only. For class
construction use the least powerful rung that acts early enough: factory
function, `__init_subclass__`, class decorator, metaclass -- metaclasses only
for `__prepare__` or dynamic `__slots__`. Import time (module top level, class
bodies, decorators, metaclass hooks) runs at load; keep heavy work at runtime.
Augmented assignment on a mutable item inside a tuple both mutates the list
*and* raises -- never place mutables in "immutable" containers. `dict.get` and
`in` bypass `__missing__`; build mapping facades on `UserDict`. A facade over
untrusted keys must raise `AttributeError` (not leak `KeyError`) and reserve
attribute syntax for a validated subset.

The two traps most worth internalizing, in executable form:

```python
class Widget:
    def __len__(self) -> int:
        return 7


w = Widget()
w.__len__ = lambda: 99  # an instance attribute named __len__ ...
assert len(w) == 7  # ... is ignored: len() resolves __len__ on type(w)


class Vector2D:
    def __init__(self, x: float, y: float) -> None:
        self._coords = [x, y]

    def __getattr__(self, name: str) -> float:  # fires only on failed lookup
        if name in ("x", "y"):
            return self._coords[("x", "y").index(name)]
        raise AttributeError(name)

    def __setattr__(self, name: str, value) -> None:  # the mandatory pair
        if name in ("x", "y"):
            self._coords[("x", "y").index(name)] = float(value)
        else:
            super().__setattr__(name, value)


v = Vector2D(3.0, 4.0)
v.x = 10.0
assert v._coords == [
    10.0,
    4.0,
]  # without __setattr__, v.x would shadow the storage
```

## 18. The Wrong Abstraction

**Duplication is far cheaper than the wrong abstraction** (Metz). Begin with
**Shameless Green**: the cheapest understandable implementation of the known
behavior -- clear, tested, localized, even if branches repeat. It is a cost
baseline that preserves the examples from which a real abstraction can later be
discovered. Tests state expected output literally rather than computing it with
production helpers (an echo chamber can be wrong twice).

When change pressure arrives, do not guess the class diagram. Apply the
**Flocking Rules**: select the most alike cases, find their smallest observable
difference, make the smallest behavior-preserving change that removes only that
difference -- repeatedly, under green tests. Let a failing behavior test reject
a plausible-but-wrong extraction (a generic `"{quantity} {unit} remain"`
template breaks the singular case, revealing that the role must own its complete
grammatical phrase). The residual factory conditional is fine: it *selects* a
role player and contains none of the selected behavior; polymorphism moves
selection to one owner, it does not abolish it.

The DRY failure pattern: extract a shared helper from identical code; a caller
later needs a slight difference; honor-bound to the abstraction, add a boolean
flag; repeat until the helper is a flag-ridden switch coupling all callers.
Existing code's apparent authority is sunk-cost reasoning. The cure runs
backward: **inline** the helper into all callers, **keep** only each caller's
path, **delete** dead branches, then **re-extract** only what the surviving
cases prove common.

Factor knowledge, not accidental text. The test: what single fact would force
all copies to change together? One named domain decision (a tax rate used by
invoices and quotes) gets one authority; two textually identical clamps governed
by unrelated upload and display limits stay separate, because either policy can
change alone. There is no conflict between DRY and waiting: similar text serving
different actors is not yet duplicated knowledge.

```python
SALES_TAX_BASIS_POINTS = 725  # one policy, one authority


def sales_tax_cents(subtotal_cents: int) -> int:
    return subtotal_cents * SALES_TAX_BASIS_POINTS // 10_000


def invoice_total(subtotal_cents: int) -> int:
    return subtotal_cents + sales_tax_cents(subtotal_cents)


def quote_total(subtotal_cents: int) -> int:
    return subtotal_cents + sales_tax_cents(subtotal_cents)


assert invoice_total(10_000) == quote_total(10_000) == 10_725
```

The same economics govern classes at all. A class must pay rent: state that
persists across calls plus behavior protecting it, or identity, lifecycle,
protocol conformance, or a cohesive multi-operation role. If a class has two
methods and one is `__init__`, it is a function (or `functools.partial`); state
with no behavior is a dataclass or dict; a namespace is a module. A custom
exception must carry structured data or be handled distinctly -- a renamed
`LookupError` does not even catch the builtin it shadows. An abstract interface
with exactly one implementation is a bet that usually loses in application code;
write the second implementation first, then extract. Choose the data structure
first and classes evaporate: Conway's Life as a set of live cells eliminates the
`Cell` class, the alive flag, and the board bounds. The reverse signal is
repetition: when several module functions pass the same parameter, that
parameter is a constructor argument waiting to exist.

```python
class Greeting:  # rent not paid: a closure with ceremony
    def __init__(self, greeting: str = "hello") -> None:
        self.greeting = greeting

    def greet(self, name: str) -> str:
        return f"{self.greeting}! {name}"


class ApiClient:  # rent paid: shared state plus the behavior protecting it
    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def fetch_user(self, user_id: int) -> dict: ...

    def fetch_order(self, order_id: int) -> dict: ...


assert Greeting("hola").greet("bob") == "hola! bob"
```

## 19. Architecture

### Model the Domain in Its Own Language

A model selects aspects of a domain to solve particular problems. Speak one
**ubiquitous language** -- conversation, tests, class names, events -- inside an
explicit bounded context; a change in language is a change in the model, so
refactor code when a deeper distinction is discovered. Do not maintain a
separate analysis model translated into unrelated code: one model serves
insight, implementation, and language together, and modelers must touch the
code. A concept is more than its datatype: a `Label` includes attaching,
filtering, and removing; state each concept's purpose and its
**operational principle** (the archetypal scenario showing how its actions
fulfill the purpose). Let the domain dominate navigation: `appointments/`,
`compliance/` areas containing their technical roles, not framework buckets a
feature is smeared across.

Classify elements by semantics: an **entity** has identity persisting through
attribute change; a **value object** is described by attributes, immutable,
operations returning new values (`Money` with currency-checked `plus`); a
**domain service** names an operation belonging naturally to no one entity; a
**module** groups cohesive concepts. An **aggregate** is a cluster kept
consistent as one unit through its root: external references point only to the
root, all mutation enters through it, invariants inside are synchronous, and
changes across aggregates coordinate through domain events and eventual
consistency. **Repositories** exist only for aggregate roots; **factories**
assemble whole valid aggregates; **domain events** are immutable records of
happenings experts care about. None are mandatory wrappers.

One model does not govern an organization. A **bounded context** names where one
model has precise meaning -- billing's `Reservation` and gate-access's
`Reservation` legitimately differ. A context map records the real relations:
partnership, shared kernel, customer/supplier, conformist,
**anticorruption layer** (translate a foreign model once at the boundary so
`minor_units`/`ccy` never leak inward), open-host service, separate ways, and an
acknowledged big ball of mud to contain rather than remodel. Spend scarce
modeling talent on the **core domain** that differentiates the system; generic
subdomains get conventional or bought implementations. Infrastructure
deceptively attracts experts because it needs no domain learning -- letting it
starve the business model is a strategic failure.

### Dependency Inversion

High-level policy must not depend on low-level mechanisms; both depend on
abstractions, and details depend on abstractions. "Inversion" is about source
dependency, not runtime control flow: at runtime checkout calls the Postgres
adapter, at design time the adapter imports the policy-owned contract. The
classic derivation: `copy_keyboard_to_printer()` names both devices, so the
valuable policy is unreusable, and a device-flag parameter makes it worse:

```python
from typing import Protocol


class Reader(Protocol):
    def read(self) -> str: ...


class Writer(Protocol):
    def write(self, character: str) -> None: ...


def copy(reader: Reader, writer: Writer) -> None:
    while character := reader.read():
        writer.write(character)
```

`copy` now contains only the reusable policy; new devices conform instead of
editing it. The abstraction belongs near the consumer: it describes what the
policy needs, not everything a provider offers. First find the invariant
policy -- a `Button` owning a `Lamp` binds two irrelevant details (how the
gesture is sensed, which device is controlled) to the durable rule "detect an
on/off gesture and relay it to a target." When third-party code cannot implement
the owned protocol, an Adapter translates at the boundary; do not distort domain
vocabulary to resemble code you do not own. DIP is not an interface before every
class: invert where policy would couple to a detail that varies, is externally
owned, or is expensive to test; judge remaining concrete dependencies by
expected volatility. Rot vocabulary for the failures inversion prevents:
**rigidity** (one change cascades), **fragility** (unrelated breakage),
**immobility** (a module cannot leave its dependency baggage), **viscosity**
(the hack is easier than the design-preserving change).

Probe unowned APIs with **learning tests** -- small tests against the real
library recording each behavior the adapter relies on (e.g.
`urljoin(base, "/users")` replaces the base path); they distinguish library
misunderstanding from adapter defect and become upgrade checks. Prove
persistence beyond the in-memory session: save through the adapter, commit,
discard the connection, reload by identity against the real engine -- a
repository fake tests policy, not mappings or transactions.

### Concentric Boundaries

Clean Architecture's Dependency Rule: every source dependency points inward --
entities (enterprise rules), use cases (application workflows), interface
adapters (controllers/presenters/gateways), frameworks and drivers. Inner code
never names an outer function, class, or framework data format, even when
runtime control flows outward: the use case declares an output port; the
presenter implements it; dynamic dispatch opposes control flow. Only simple
boundary data shaped for the inner policy crosses -- converting an HTTP request
or ORM row at the adapter, never passing entities out to serializers. The
result: business rules testable without UI, database, or web server, and each
external technology replaceable at its adapter.

```python
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class QuoteResponse:
    total_cents: int


class QuoteOutputPort(Protocol):  # inner circle declares the port
    def present(self, response: QuoteResponse) -> None: ...


def quote_stay(
    nightly_cents: int, nights: int, output: QuoteOutputPort
) -> None:
    if nights < 1:
        raise ValueError("a quote requires at least one night")
    output.present(QuoteResponse(nightly_cents * nights))


class CollectingPresenter:  # outer circle imports and implements the inner contract
    def __init__(self) -> None:
        self.responses: list[QuoteResponse] = []

    def present(self, response: QuoteResponse) -> None:
        self.responses.append(response)


presenter = CollectingPresenter()
quote_stay(25_000, 3, presenter)
assert presenter.responses == [QuoteResponse(75_000)]
```

Hexagonal (Ports and Adapters) makes the boundary executable: a **port** names a
purposeful application conversation; adapters translate each UI, database, or
service to it; primary actors drive the application while it drives secondary
actors. The falsifiable test is independent execution -- drive the application
from an acceptance harness with an in-memory adapter before either the GUI or
the database exists. If a capability exists only in a widget handler, the
primary boundary leaked; if behavior cannot run without SQL, the secondary one
did. Write use cases against ports, not fields and vendor calls. Apply ceremony
proportionally: one stable UI and simple database may not need a
DTO/port/gateway per operation -- the cheap invariants are that business rules
import no framework and run without booting infrastructure.

MVC's original point survives in every layered descendant: the model contains no
information about how it is displayed; views are presentation filters querying
it; a coordinator translates gestures into messages, so any command sequence is
reproducible by tests without a mouse. DCI adds that a use-case algorithm
spanning several objects deserves one reviewable home: a context maps
participants to roles (`SourceAccount.transfer_to(destination)`) instead of
scattering the workflow across data-owner methods or growing every use case onto
`Account`. Data objects keep rules intrinsic to valid state; contexts own
cross-object sequences.

### Packages and Releases

Package design balances three cohesion forces: reuse-release equivalence (the
unit of reuse is the unit of versioning), common closure (classes changing
together belong together -- favored early), and common reuse (classes not reused
together should not be grouped -- favored as consumers stabilize). Dependency
principles: keep the package graph acyclic (a cycle is one release unit
regardless of names); depend toward stability (stable = expensive to change
because depended-upon, not "rarely edited"); and stable packages must be
abstract enough to extend (SAP = DIP at package scale). A stable, concrete
package is a zone of pain; an abstract package with no clients is a zone of
uselessness. In Python: stable packages hold client-owned Protocols, value
types, and policy; volatile adapters live at the leaves and import inward; the
composition root quarantines concrete construction. Principles diagnose;
patterns repair -- choose a pattern only after naming the dependency problem it
answers.

## 20. Concurrency: Separate What from When

Concurrency is architectural policy with scheduling, cancellation, ordering,
partial-failure, and shutdown obligations; measure the workload before paying.
Python's envelopes: threads (shared memory, GIL caveats), processes (real CPU
parallelism, IPC serialization), and `asyncio` (cooperative tasks that must not
block the loop -- offload blocking calls with `asyncio.to_thread`). Starting
workers is easy; identifying results, propagating failures, and shutdown are the
design. Keep domain decisions sequential and pass immutable values to a
coordinator owning task lifetime and the concurrency bound (`TaskGroup` plus a
semaphore makes the bound part of the interface); prefer partitioned data or one
mutable owner over shared writable objects, and put the lock and invariant in
one owner. Parallel reduction depends on algebra, not cores: tree reduction
requires associativity, out-of-order workers commutativity -- parallelizing an
aggregation without those laws corrupts output. Test coordination by
*controlling* an interleaving (a probe recording `max_active`) and wait for
evidence, never time: a fixed sleep is slow when work is fast and flaky when the
runner is loaded; await a completion future or poll a condition with an explicit
timeout. Treat a rare timing failure as a defect, not noise.

## 21. The Functional Counterweight

The skeptics expose real design pressures. Armstrong: functions and data support
different reasoning -- a pure function is understood from its contract, a
declarative value inspected without reconstructing a timeline -- and accessors
do not manage state, they conceal where mutation occurs. That objection lands on
classes whose accessors permit arbitrary read-modify-write; it does not land on
invariant-preserving transitions, immutable values, or one explicit owner, which
reduce the states a reader must consider rather than renaming access. Not every
value needs an owning object: use a builtin or immutable record with free
functions when its fields describe it completely; add value-object behavior when
one authority must preserve an invariant; use a mutable entity when identity and
transitions are domain facts. Method placement follows ownership, not a tax
every data shape pays.

Will: strict per-object state ownership turns program state into a containment
tree, forcing an operation over two distant descendants up to their common
ancestor with forwarding all the way down -- while freely distributed mutable
references recreate global-history reasoning even with hidden fields. The
practical move is his qualifier "to the extent we have state": reduce mutable
state with pure functions and immutable values so the ownership hierarchy stays
shallow, then coordinate remaining effects explicitly. Grammar proves nothing
about placement (`message.send()` vs `sender.send(message)`); a free function,
domain service, or use-case coordinator is the better home when an operation
spans several values and protects no receiver's invariant. A wrong function
boundary also fails more cheaply than a wrong method: moving it does not rewire
identities and data layout -- use that revision cost as a test.

**Functional core, imperative shell** (Bernhardt) separates two
dangerous-together complexities: path complexity (branches, domain decisions)
and dependency complexity (databases, clocks, I/O). Put decisions in a core of
pure transformations over immutable values -- give it the current time, receive
decision values back -- and keep the shell's control flow short and linear:
gather inputs, invoke the core, execute the effects.

```python
from dataclasses import dataclass


@dataclass(frozen=True)
class ExpirationDecision:
    expired_user_ids: tuple[str, ...]


def decide_expirations(
    last_paid_days: dict[str, int], cutoff_days: int
) -> ExpirationDecision:
    expired = tuple(
        uid for uid, age in sorted(last_paid_days.items()) if age > cutoff_days
    )
    return ExpirationDecision(expired)


assert decide_expirations(
    {"a": 40, "b": 10}, cutoff_days=30
) == ExpirationDecision(("a",))
```

The core supports exhaustive deterministic tests without mocks; the nearly
branch-free shell needs focused integration checks. An immutable value object
combining data and methods that return replacement objects ("FauxO") shows that
combining code with data and mutating state are independent choices. Value
boundaries also make relocation and actor-style concurrency easier. At scale,
expect many functional cores each in a small imperative cell -- not one giant
pure core in one giant shell.

## 22. Design Patterns in a Dynamic Language

A pattern is name + problem + solution roles + **consequences**; applying the
shape while ignoring its costs is not using it. Two catalog-wide defaults:
program to an interface, and favor composition -- defaults for controlling
dependencies, not commands to manufacture interfaces. Patterns are relative to
the language (Norvig): **invisible** (absorbed by syntax), **informal** (prose
recipe reimplemented per use), **formal** (implemented once in a library).
Prefer the highest available level: a class object is a factory, a function is a
Command or Strategy, a generator is Iterator, a module is a Facade,
`functools.cache` is memoization. Strategy without the hierarchy:

```python
from collections.abc import Callable


class PricedOrder:
    def __init__(
        self,
        total_cents: int,
        promotion: Callable[["PricedOrder"], int] | None = None,
    ) -> None:
        self.total_cents = total_cents
        self._promotion = promotion

    def due_cents(self) -> int:
        return self.total_cents - (
            self._promotion(self) if self._promotion else 0
        )


def fidelity_promo(order: PricedOrder) -> int:
    return order.total_cents // 20


assert PricedOrder(10_000, fidelity_promo).due_cents() == 9_500
```

Use a strategy object when policy carries configuration, several operations, or
state across calls. Pattern literacy is first *reading fluency* (frameworks
chose patterns on your behalf) and second a *refactoring target* -- begin with
the smell, show the structure before and after. Treat selection as a hypothesis:
state the applicability condition and what evidence would disqualify it. Gamma's
own revised weighting kept Composite, Strategy, State, Command, Iterator, Proxy,
Template Method, Facade in the core; added Null Object and Dependency Injection;
and called Singleton almost always a smell -- concentrate one-instance
construction in the composition root and pass the object.

Distinctions that pay:

- **Facade vs Adapter vs Bridge:** a facade designs a simpler purpose-specific
  interface over a subsystem; an adapter translates an existing provider to a
  target contract the client already owns; Bridge separates an abstraction
  family from an implementor family so both vary independently (features x CAD
  versions) -- one axis composes the other instead of a cross-product of
  subclasses.
- **Template Method vs Strategy:** Template Method fixes the skeleton in one
  base method (Hollywood principle: the base calls the subclass), with abstract
  *primitive operations* and optional *hooks*; subclasses override steps, never
  the skeleton. Strategy composes the varying policy as an injected
  collaborator -- swappable at runtime, testable alone, often a function. Prefer
  Strategy when steps vary independently; Template Method when each subclass is
  one complete workflow variant and the sequence is the invariant.
- **Composite:** uniform `render()` over leaves and containers; child mutation
  is a separate transparency-vs-safety decision -- do not advertise `add` on
  leaves that must reject it.
- **Observer:** one-to-many for *optional* reactions. Its contract must define
  registration lifetime, ordering, sync vs async delivery, and observer failure.
  Required workflow (payment recorded before an order is valid) stays in the
  visible call path; publish only the optional event.
- **Decorator:** wraps preserving the interface, one orthogonal responsibility
  per wrapper; assembly order is behavior (`Audited(Retrying(gateway))` !=
  `Retrying(Audited(gateway))`), and internal self-calls bypass the wrapper. An
  explicit pipeline over a list of transforms can beat a wrapper chain when
  ordering and failure policy need one owner.
- **Iterator/Visitor:** generators formalize Iterator -- a reusable iterable
  returns a *fresh* iterator per `__iter__`; an object returning itself is
  consumed once. Visitor buys new cross-cutting operations over a stable element
  family at the cost of hard new elements; in Python a `match` over a closed
  union often serves. Decide loudly what an unsupported element/visitor pair
  does.
- **Command/State/Memento:** a command reifies a request that must be queued,
  logged, or undone; a state object moves mode-dependent behavior out of
  repeated conditionals while identity stays stable; a memento restores state
  through an opaque token only its originator interprets.
- **Chain of Responsibility:** ordered handlers, decoupled sender; define what
  happens when no handler accepts.
- **Flyweight/Proxy:** share only immutable intrinsic state; a proxy controls
  access (lazy, remote, guarded) behind the subject's contract. A handle should
  forward only the operations its ownership contract supports -- wholesale
  `__getattr__` forwarding hands callers the operations the wrapper exists to
  control.

Template Method in miniature -- the skeleton is final, the primitive operation
abstract:

```python
from abc import ABC, abstractmethod
from typing import final


class Importer(ABC):
    @final
    def run(
        self, source: str
    ) -> tuple[str, ...]:  # template: the invariant sequence
        records = tuple(self.parse(row) for row in source.splitlines())
        if not records:
            raise ValueError("import produced no records")
        return records

    @abstractmethod
    def parse(self, row: str) -> str: ...  # primitive operation


class CsvImporter(Importer):
    def parse(self, row: str) -> str:
        return row.split(",", maxsplit=1)[0]


assert CsvImporter().run("Ada,admin\nLin,reader") == ("Ada", "Lin")
```

**Construction** is where concrete types enter. The default: an object that
*uses* a collaborator does not also *choose* its concrete type or lifecycle.
Leaf values (money, exceptions, local collections) are created freely;
replaceable service collaborators enter through the constructor, selected in a
composition root or small factory -- an optional parameter with a production
fallback (`payments or StripeGateway("live")`) still hides the dependency. A
localized factory switch is honest construction policy; registration factories
buy open extension at the cost of identifier governance and an explicit
unknown-key policy. Abstract Factory keeps a product family consistent; Builder
separates ordered construction from representation; Prototype clones an exemplar
(define clone depth and resource ownership first). When domain logic determines
topology, compute a lightweight plan, then assemble in a separate step. Logic
classes receive collaborators; construction classes assemble them -- a
configuration branch belongs in the factory, a pricing branch does not.

**The type-operation matrix:** object organization groups a type's operations
(new variants cheap); functional organization groups one operation across types
(new operations cheap):

```python
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Circle:
    radius: float


@dataclass(frozen=True)
class Rect:
    width: float
    height: float


type Shape = Circle | Rect


def area(shape: Shape) -> float:
    match shape:
        case Circle(radius):
            return math.pi * radius**2
        case Rect(width, height):
            return width * height


assert area(Rect(3.0, 4.0)) == 12.0
```

Choose the orientation matching the expected extension axis; a registry keyed on
argument types covers multiple dispatch. Finally, program *on* the language:
build small domain abstractions from functions, protocols, context managers, and
modules until code expresses the problem's vocabulary -- and apply Norvig's
English-translation test: if "count swarm monsters" reads back as "map each
monster to zero or one, then reduce by addition," the implementation sits below
the problem's level. Pythonic means composing with the language's protocols, not
exhibiting its features.

## 23. Tests Are Executable Explanations

Tests are often a codebase's most concrete usage documentation, and code
conforms to tests, not the other way around: when a test fails, fix the code,
and never delete, weaken, or bypass the test to go green -- if the test itself
is wrong, align with its owner first. For any bug fix, write the reproducing
test first and watch it fail; red-to-green proves both the bug and the fix.

Make the behavioral claim dominant: the top level reads "for this input, expect
this output or effect," with irrelevant setup hidden behind small domain helpers
or **test data builders** (fluent defaults so tests state only the data under
test and constructor changes touch one place). Use the simplest input exercising
the branch (`-1` says "negative" better than an arbitrary decimal), name tests
`test_<what>_<expected_behavior>`, report the triggering input with expected and
actual, and collapse cases differing only in inputs into one parametrized test.
Multiple assertions verifying one coherent state transition are one test.

Classify messages from the object under test's perspective: assert an incoming
query's return value; assert an incoming command's resulting public state; test
self-sends through the public behavior that uses them; let outgoing queries be
the supplier's problem; and for an outgoing command, assert the effect at the
receiving boundary with a **hand-written behavioral fake** -- never an internal
call count. Test outcomes, not call sequences; "but for" structure (changing one
variable changes the result) proves a test cannot pass by accident.

```python
from typing import Protocol


class NoticeSender(Protocol):
    def deliver(self, account_id: str, message: str) -> None: ...


class RenewalReminder:
    def __init__(self, sender: NoticeSender) -> None:
        self._sender = sender

    def send(self, account_id: str, days_remaining: int) -> None:
        self._sender.deliver(account_id, f"{days_remaining} days remain")


class CollectingSender:
    def __init__(self) -> None:
        self.deliveries: list[tuple[str, str]] = []

    def deliver(self, account_id: str, message: str) -> None:
        self.deliveries.append((account_id, message))


sender = CollectingSender()
RenewalReminder(sender).send("acct-7", 3)
assert sender.deliveries == [("acct-7", "3 days remain")]
```

Writing that test *discovered* `NoticeSender` -- **interface discovery**: when
the object under test must send a message to a collaborator that does not exist,
name the message the test needs and let the protocol become the contract before
any implementation. Skip it and the first concrete implementation's accidental
shape becomes the interface.

**Only mock types you own.** A mock of a third-party class encodes a guess about
its behavior that can silently diverge on upgrade while the test stays green.
Define a narrow owned protocol, write one thin adapter against the real library,
mock only the owned protocol, and verify the adapter with learning/integration
tests against the real dependency. Never mock a value (`Money` is data, not a
peer); pass real instances. Use real implementations wherever practical -- real
database, real files -- and avoid `unittest.mock`/`MagicMock`/`patch` entirely:
a magic proxy that records calls tests implementation details and keeps passing
while real code breaks; a hand-written fake is a simplified real implementation
that tests behavior.

Test difficulty is production diagnosis, not tooling complaint:

```text
+--------------------------+----------------------------------+----------------------------------+
| Test smell               | Design defect                    | Production remedy                |
+--------------------------+----------------------------------+----------------------------------+
| Bloated constructor      | Too many dependencies (SRP)      | Split into cohesive peers        |
| Confused object          | Mixed abstraction levels         | Extract the tangled role         |
| Too many expectations    | Structural coupling              | Assert coarse outcomes           |
| Mocking a concrete class | Missing role interface (DIP)     | Extract a Protocol               |
| Mocking a value          | Data treated as a peer           | Pass real values                 |
| Implicit dependency      | Hidden global/singleton lookup   | Inject explicitly                |
+--------------------------+----------------------------------+----------------------------------+
```

Process: before unit tests, a failing **acceptance test** states the feature end
to end (the outer loop); for a new system, build a **walking skeleton** first --
the thinnest deployable end-to-end slice -- so build, deployment, and
integration risks surface when cheapest. Inside, the TDD micro-loop (no
production code without a failing test; only enough test to fail; only enough
code to pass) with emergent design moves: breaking out an overloaded object into
peers, budding off a new role behind a fake, bundling up a collaborator cluster.
Reach green with the easiest understood implementation, then refactor. Suites
obey **F.I.R.S.T.** -- fast, independent, repeatable, self-validating, timely --
because a slow or flaky suite gets abandoned and takes the refactoring safety
net with it. Never `sleep` in async tests: poll a probe to a deadline or await a
completion signal. Freeze time for time-dependent code. Domain objects notify
listener protocols (`AuditListener`) rather than calling loggers; logging
adapters implement them at the boundary.

Treat the loop as discipline, not ritual: add characterization tests before
changing uncertain legacy behavior, and concentrate evidence where subtlety and
failure cost are high -- the rounding boundary and invalid-rate contract of a
monetary calculation, not another accessor test. A coverage percentage is not
the goal; an untestable contract is never excused by apparent simplicity.
Testability is design feedback: code with little hidden state, one task,
deterministic behavior, and few dependencies is easy to test, and a nightmarish
setup is evidence to reconsider the design.

Verification is broader than one feedback loop. Types establish shape facts; a
loop invariant proves what each iteration preserves; a single boundary check
validates untrusted input before preconditioned internals run; assertions expose
invariants for review and diagnostics; focused examples probe boundaries a proof
sketch omits. Place each condition at the boundary that owns it -- do not
recheck sortedness at every binary-search iteration. A debugger session is
transient evidence: once the cause is known, leave a durable artifact
(regression test, assertion, renamed contract, instrumentation). Reliability is
an evolutionary search for counterexamples: no single construct ban, proof, or
coverage number addresses typos, omitted actions, interface mismatches, broken
representations, and surprising scenarios all at once. Test the complete
predicate rather than the fragment that distinguished past examples; treat one
interface mismatch as evidence about its whole call-site family; give extra
scrutiny to recently changed regions -- years of success do not exercise the
first exhaustion or novel combination, and a dormant defect can run correctly
thousands of times before resource exhaustion triggers it. Keep diagnostics
weaker in assumptions than ordinary code (a structure printer that dereferences
every link is least useful when the structure is corrupt). An error log's real
value is calibration -- unstable regions, repairs causing repairs -- not
inoculation.

## 24. Literate Programming

A literate program treats a substantial executable program as a message from
author to readers: code sections live inside a human-oriented expository
narrative, and one authoritative source yields two projections -- **tangle**
assembles chunks into compiler-valid order, **weave** produces the typeset
account with cross-references and indices. Structured procedures can each be
intelligible while the reader still cannot see the forest: why the procedures
exist, why a representation supports an algorithm, how the parts establish the
result. Writing the explanation while the design is still open is the method's
strongest form: state the contract, representation choice, invariant, and
credible alternative in prose *before* the mechanics become familiar, and when
the account needs hand-waving, inspect the design -- an undefined edge case or
misplaced responsibility is usually why the explanation fails.

Guard against the **definitional fallacy**: docstrings, Javadoc, and POD are the
structural *converse* of literate programming -- documentation embedded in
compiler-ordered code, unable to reorder blocks or accumulate a chunk across
narrative locations. The operational checklist for the real thing: intermingled
article-structured prose and code; human-chosen section ordering with a tangle
step restoring machine order; and generated documentation with cross-references.
Six attributes mark a genuine literate program: literate (essayist) quality,
psychological order, integrated documentation, navigation apparatus, pretty
printing, and **verisimilitude** -- code and document generated from one source,
so drift is structurally impossible.

### Narrative Order Is Not Execution Order

Keep five orders distinct: discovery order, explanatory order, logical
refinement, emitted source order, and runtime execution. Do not let dependency,
declaration, or file order dictate teaching order -- start with the concept that
removes the most uncertainty. Usually that is the data: "Show me your tables,
and I won't usually need your flowcharts" (Brooks). Presenting a central
representation before the code that manipulates it makes the processing obvious;
code shown first forces the reader to simulate operations on unstated
structures. In a pipeline, the result and top-level plan may remove more
uncertainty than element mechanics -- and Python often permits that order
directly, since helper names resolve at call time:

```python
from collections import Counter
from collections.abc import Iterable


def most_common_words(
    lines: Iterable[str], *, limit: int
) -> list[tuple[str, int]]:
    """Rank whitespace-delimited words after folding to lowercase."""
    return Counter(extract_words(lines)).most_common(limit)


def extract_words(lines: Iterable[str]) -> list[str]:
    return [word.lower() for line in lines for word in line.split()]


assert most_common_words(["b a", "a"], limit=1) == [("a", 2)]
```

Reordering machinery enables a presentation policy but does not choose one --
even Knuth's own programs sometimes open with `#include` noise. Revise discovery
order into the reader's argument; an author's stream of consciousness is not a
teaching order. One stable subject can need several explanations (tutorial vs
terse reference); consistency requires one shared authority, not one document
per audience. And exposition selects: more than half of collected research notes
never reach the final text, because durable explanation keeps only what still
helps the reader act.

Section discipline: each section carries prose commentary, optional definitions,
and code, with a descriptive title acting as an in-place comment and
data-reduction placeholder at every reference site. Keep fragments
single-purpose and small (roughly ten lines; one screen per section as a review
heuristic, not a quota). Treat tangling as **static assembly**, not a mutable
script: parse uniquely named chunk definitions, reject duplicates, make
exactly-one-use the default with visible exceptions, keep a root chunk owning
output order -- so moving an explanatory section is a presentation change, not
an execution change. Preserve target-language spelling and indentation in
tangled output (readable generated files keep compilers, debuggers, and humans
working), and state the ownership policy: generated-and-read-only, synchronized,
or deliberately handed off. Map compiler diagnostics and stack traces back to
the literate source (`#line` directives or a line-mapping table); debugging
friction against unmapped tangled output is the historical adoption killer.

The chunk vocabulary in miniature (noweb notation): `<<*>>=` names the root that
owns output order, references expand recursively, and `@` returns to prose:

```text
<<*>>=
<<imports>>
<<count words>>
@

<<count words>>=
counts = Counter(words)
@
```

When teaching a system as feature layers, make every prefix buildable and pair
each layer with executable scenarios, so a reader answers "why does this line
exist" by changing it and running the layer's tests. Mark deliberately
incomplete teaching fragments as fragments; do not distort program structure to
make every displayed snippet runnable.

### The Admission Test, and the Cheaper Contracts

Use an **ordering gap** as the admission test: pay for non-trivial tangling only
when the reader's conceptual sequence materially differs from the order the
language requires. A woven document that retains compiler order has not
purchased human ordering. Below that threshold, cheaper contracts serve:

- **Source-order documentation** (Docco-style): adjacent comments rendered
  beside code, source order preserved, ordinary source the sole authority.
  Improves local reading; claims no narrative.
- **A generated whole-program listing** for a slow self-review pass -- read
  start to finish away from editor navigation, mark discontinuities, fix the
  source, regenerate.
- **Inverted lexical defaults** (Bird tracks): prose is the unmarked default,
  code lines carry a marker, extraction preserves line and column
  correspondence -- prose-led source without a macro engine, at the cost of no
  reordering.

Apply full literacy selectively and incrementally: theory-motivated model
kernels may deserve narrative; routine adapters need a precise boundary contract
and tests. Match depth to proof burden -- a subtle loop earns its invariant
explained; `load_json` earns one contract line. Neither mandatory prose around
obvious assignments nor an invariant repeated in narrative, chunk introductions,
and comments: one authority, cross-referenced. Avoid both organizational
failures: compiler order as the plan (gives up ordering) and preserved discovery
ramble (only the author can traverse it). Support random access too --
maintainers enter at a defect, not page one; generate tables of contents,
chunk/symbol cross-references, and semantic index entries (a
`# system-dependency:` marker category beats a manually maintained porting
checklist).

### Executable Documents

An executable document coordinates computation across prose, code, and
artifacts -- which creates contracts static documentation lacks. Make explicit:
returned *value* vs printed *output* (a downstream block consumes one or the
other); fresh process vs persistent session (a session for discovery; rerun the
settled path from declared inputs for any claimed result); displayed source vs
expanded body (what program did the interpreter actually receive?); and stored
snapshot vs live producer for every dependency. Inline expressions bind prose
claims to computation -- reporting `b[2]` instead of a hand-copied number
eliminates transcription and misindexing drift, and re-knitting updates every
embedded result. Separate parsing, evaluation, and rendering: the evaluator
emits typed result channels (source, output, warning, error, figure) that output
policy filters per format -- error continuation is policy (a teaching document
may continue; a claimed publication build fails before presenting partial output
as complete). Evaluation is code execution, not preview: keep confirmation at
the trust boundary for documents you did not write.

Why the result channel cannot stay implicit:

```python
from contextlib import redirect_stdout
from io import StringIO


def calculate() -> int:
    print("starting")  # the output channel
    return 2 + 2  # the value channel


captured = StringIO()
with redirect_stdout(captured):
    value = calculate()
assert value == 4 and captured.getvalue() == "starting\n"
```

Notebooks: arbitrary cell execution lets the displayed definition diverge from
the kernel value that produced an output -- the visible text may never have
executed. Restart the kernel and run top-to-bottom before treating output as
evidence. Hygiene: one logical task per cell; parameters in top-level config;
pin dependencies and capture environment metadata; notebook-aware diffing;
extract reusable logic to tested modules. Raw whole-notebook export dumps an
uncurated transcript; selective tangling (nbdev-style `#export` cells with
generated `__all__`) preserves the exploratory journal beside production
modules. A **reactive document** makes dependency order executable -- each
derived cell declared once, the runtime scheduling from dependencies -- but its
promise, invalidation, cycle, and side-effect semantics must be inspectable;
keep calculations pure and effects at visible leaves.

### Reproducibility

Reproducibility (an independent reader reruns the published code on the
published data and gets the reported result) is weaker than replication (new
data, independent experiment); name which claim an artifact supports. The
evidence spectrum: publication only -> code -> code + data -> code + data +
parameters/environment -> full replication. Scientific code has two review
obligations: peers must be able to rerun the analysis *and* assess the model
well enough to try another method -- runnable code serves the first, explanation
the second, and neither substitutes. Interactivity and reproducibility are
separate axes: a live figure can depend on an undisclosed session; a headless
build can regenerate everything. Classify each artifact: rebuildable from the
declared environment, or preserved-only with the missing dependency stated.

Verify by destruction: delete every claimed derived output, verify absence,
rebuild through rules naming data, parameters, code, and the locked environment,
and compare against the reviewed result -- from a fresh checkout, not the
author's dirty session (`make verify-reproducible`). A button displaying a
cached artifact proves access, not reproducibility; and a successful rerun does
not certify the science. Caches are disposable optimizations: key them from a
dependency manifest (source, options, input hashes, interpreter and lock-file
identity), never source text alone, and do not cache blocks whose product is an
uncaptured side effect. A dynamic document lives inside a research compendium --
data, tests, environment locks, build -- that supplies what the document cannot.

### Ownership, Synchronization, and Longevity

The classic maintenance objection: for rapidly changing code, keeping a separate
literate artifact synchronized can cost more than readable ordinary source -- an
explanation that drifts increases reader work. Knuth's opposite experience
(faster, more reliable development; indispensable beyond what he could hold in
mind) is one expert's testimony, not a controlled result. Resolve by artifact
ownership and change pressure: ordinary source primary when production code
changes quickly; one authoritative literate source when human ordering earns
review or teaching value; generated documentation volumes for long-lived
systems; **bidirectional synchronization** (Entangled-style provenance markers,
per-chunk hashes, stop on simultaneous edits) when both views must be
editable -- never two silently competing authorities, and never call
hand-polished generated output "synchronized." Test the whole workflow:
authoring, debugging, conflicts, onboarding, reproduction.

Stability and re-editability are different contracts. Freeze observable behavior
when users and archives depend on it; give incompatible improvements a new name
or version rather than silently redefining the stable operation ("improvable" is
not a stopping condition -- every program admits another local improvement).
Keep the source inspectable and variable meanwhile: change files (`@x/@y/@z`
overlays) express platform variants without forking the reference program. At
team scale the governing model is a **reference manual**, not a novel: align
sections with the domain's authoritative spec for direct navigation, restrict
automatic prettyprinting to what the programmer chose, and make the tangler
content-hash its output so unchanged bytes do not trigger rebuild cascades. For
software expected to outlive its authors, transferring the theory, rejected
alternatives, and compatibility promises is part of programming -- documentation
after the decision is lost is too late.

### Reading Complete Programs

Study complete working programs the way engineers study finished structures --
system-level lessons about decomposition and representation do not survive in
snippets -- but do not impose linear reading on unfamiliar production code.
Investigate actively: state a hypothesis about a routine's contract, then test
it with traces, temporary renames, instrumentation, or a stripped-down reference
implementation kept separate from the authority. A reference probe that
disagrees on unsorted input just *discovered* the production routine's
sorted-input precondition -- record the contract; ship the rewrite only if tests
and workload show the simpler contract suffices. Enter a large codebase by
tracing one concrete end-to-end operation; get a clean build and a tiny visible
change first; isolate new libraries in standalone probes. For groups: a prepared
explanation transfers one orientation (one question, real code beside the
smallest model that exposes its mechanism); a recurring facilitated club trains
investigation itself -- predict, trace, and construct counterexamples before the
facilitator explains. Literate presentation is an evidence surface, not a
verdict: McIlroy bought Knuth's discipline and rejected the result --
intelligible construction explains an unwise choice as well as a wise one, so
judge the engineering separately against workload, alternatives, and failure
policy.

## 25. Performance, Precision, and Boundaries

Readability includes whether an implementation is fast enough, bounded enough,
and precise enough for its workload -- a longer design is justified when it
makes each constraint local and legible. The trailing-window counter case: a
timestamped history is direct but unbounded; a bounded bucket design is ~twice
the code with constant memory, constant queries, isolated clock access, and an
explicit one-part-in-60 precision loss. Evaluating by line count alone misjudges
it. Compare code size, query cost, memory bounds, extensibility, testability,
and error *together*; bounded approximation is a feature when its precision
bound is explicit and sufficient. The design test: can a reader change one
interval, clock source, or bound without reconstructing the rest? Then the
structure buys local reasoning; if not, it is ceremony. Asymptotic or benchmark
superiority matters only when its crossover point intersects the actual
operating domain, and an elegant invariant does not guarantee speed -- test
performance on realistic distributions even after the proof. Keep candidate
implementations behind one result contract and let representative timing pick,
and one expert's workload judgment ("parallelism rarely helped me") does not set
your default.

Floating point is not real arithmetic: binary floats cannot represent most
decimal fractions, cancellation and absorption lose precision, so never test
`==` -- compare within relative and absolute tolerance (`math.isclose`).
Software requiring bit-identical cross-platform results (layout engines, money)
uses scaled-integer fixed point with explicit rounding, never platform floats.
Money is integer cents throughout this treatise for the same reason.

```python
import math

assert 0.1 + 0.2 != 0.3
assert math.isclose(0.1 + 0.2, 0.3)
```

Text follows the **Unicode sandwich**: decode bytes to `str` at input
boundaries, process only normalized `str` inside, encode at output. Visually
identical strings can differ by code-point composition, so normalize
(`unicodedata.normalize("NFC", text)`) before storing or comparing; `casefold()`
after normalizing for case-insensitive comparison; state encodings explicitly
rather than trusting platform defaults, and never `errors="ignore"` away the
evidence of a wrong guess. Normalize machine distinctions the contract declares
irrelevant (line endings, record padding) at the boundary -- unless the exact
bytes are the data.

```python
import unicodedata

composed, combining = "caf\u00e9", "cafe\u0301"
assert composed != combining  # visually identical, different code points
assert unicodedata.normalize("NFC", composed) == unicodedata.normalize(
    "NFC", combining
)
```

Security is mechanism-level, not review-time: bounded writes over unbounded
ones; atomic file-descriptor operations over check-then-open (TOCTOU races);
`tempfile.mkstemp` over predictable paths; the `secrets` module over `random`
for tokens; scrub privileged environments; `os.replace` for atomic file
publication. A vulnerability needs privilege plus attacker-supplied input --
structure those paths so the vulnerable pattern cannot be written.

## 26. Simple Design and Refactoring

Beck's four rules of simple design, in priority order: **passes the tests**
(difficulty testing important behavior is itself evidence of wrong
dependencies); **reveals intention**; **contains no duplicated knowledge**
(parallel hierarchies needing coordinated additions count; textual twins serving
independent decisions do not); **fewest elements** consistent with the first
three. The fourth reverses the flexibility argument: ports, layers, and hooks
serving none of the first three rules make change harder, so the burden of proof
is on speculative structure. A small policy can satisfy all four without
machinery:

```python
LATE_FEE_CENTS_PER_DAY = 250


def late_fee_cents(days_late: int) -> int:
    return 0 if days_late <= 0 else days_late * LATE_FEE_CENTS_PER_DAY


assert late_fee_cents(3) == 750
```

A `LateFeeCalculator` with factory and Strategy protocol adds elements serving
nothing -- until real fee variants exist. The companion economic objective
(Metz's TRUE): transparent consequences, reasonable cost-to-benefit, usable in
unanticipated contexts, exemplary for the next maintainer. North's CUPID
properties -- composable, Unix-like single purpose, predictable within visible
bounds, idiomatic to the intended reader, domain-based -- are directional
centers with diminishing returns, not a certification scheme.

Audit the concept map with four review criteria: **motivation** (every concept
has a purpose a user could state -- a reentrancy guard flag usually hides a
motivated concept like "skip no-op updates" that stops the same recursion);
**no redundancy** (two concepts, one purpose: unify `star` and `flag`);
**no overloading** (one concept, two purposes: separate read-access from
subscription instead of one `befriend`); **uniformity** (variants support the
same operational principle -- a check deposit that silently revokes funds later
is not a deposit variant but a pending-clearance lifecycle).

**Refactoring** is a series of small behavior-preserving transformations under
green tests -- without tests and behavior preservation it is restructuring with
different risk. Its economics: programming constantly rereads surrounding code,
so disorder charges every later change; there is no separate cleanup phase that
ever arrives. Spend a modest continuous fraction (~10-20%) of feature work
reducing the complexity each change exposes (strategic programming), and leave
touched code cleaner than found. Wear one hat at a time -- add behavior, or
improve structure -- switching deliberately, in steps small enough that a
failing test identifies the last move. Refactor preparatorily ("make the easy
change, then make the change"), during comprehension, and opportunistically; do
not schedule grand cleanups or polish dead code cheaper to delete. The rule of
three is a reminder to delay, not a threshold.

Smells are hypotheses paired with moves: mysterious name -> rename (naming
trouble signals deeper malaise); long function -> extract at the point you'd
write a "what this block does" comment; divergent change and shotgun surgery are
dual change-amplification smells -> split or gather; **feature envy** -- a
method spending its time on another object's data -> move it to the data owner
(`rental.charge()`, not a `Statement` recomputing it); data clumps (delete one
value; if the rest stop making sense, extract the clump); primitive obsession ->
value types; message chain -> hide delegate; middle man -> remove it; repeated
switches -> polymorphism (one isolated switch is fine); refused bequest -> push
down or replace subclass with delegate; speculative generality -> prune. The
catalog's moves are deliberately paired inverses (extract/inline, hide
delegate/remove middle man, replace query with parameter/replace parameter with
query): choose the direction that addresses observed friction, and reverse a
move that added navigation without hiding a decision.

Feature envy, moved home:

```python
class Rental:
    def __init__(self, days: int, rate_cents: int, loyal: bool) -> None:
        self.days = days
        self.rate_cents = rate_cents
        self.loyal = loyal

    def charge_cents(self) -> int:  # the rule lives with its data
        base = self.days * self.rate_cents
        return base * 9 // 10 if self.loyal else base


def statement_line(rental: Rental) -> str:  # no longer envies Rental's fields
    return f"{rental.days} days: {rental.charge_cents()}"


assert statement_line(Rental(5, 20, loyal=True)) == "5 days: 90"
```

When the destination is unknown, flock (Section 18): compare the most similar
cases, remove the smallest difference, keep tests green. To settle a behavior
question, write a real test in the suite, not a scratch probe -- green means
done, red is the answer. If it is broken and you are looking at it, it is yours
now.

## 27. A Practical Reading and Revision Procedure

1. **State the reader's task.** "Make this cleaner" supplies no criterion;
   "change the trailing window from 60 to 90 seconds without altering clock
   ownership" defines the required mental model. For long-lived systems include
   the temporal task: who interprets this after the authors leave, and what
   compatibility cost a change may impose.
2. **Write the plain-language account** of behavior, sequence, and constraints
   without the implementation's vocabulary. Difficulty identifies the undefined
   concept or mixed task.
3. **Compare code with account**, looking for: names describing circumstance
   rather than effect; vanished units or hazardous state; comments restating
   mechanics; nesting or flags keeping completed cases open; expressions
   requiring simulation; over-scoped mutation; interleaved tasks; helpers adding
   navigation without hiding a concept; hidden control flow; requirements
   implemented more generally than users need.
4. **Make the smallest explanatory change** that removes the actual burden: a
   rename, a named local, a guard, a contract comment, a wrapper, and only then
   a new component. An investigation probe may be a broad rewrite; what ships is
   the smallest change the discovered contract needs.
5. **Verify behavior and reader evidence:** run the tests, inspect failure
   output as interface, ask a colleague to interpret ambiguous APIs (or list
   plausible wrong readings), re-read from the call site, and measure the
   assumptions that determine the design.
6. **Stop when the marginal gain disappears.** Further churn has a cost; stop
   when the code is easy enough for the stated task.

## 28. Compact Decision Rules

Names, comments, layout:

- Use a longer name when scope or ambiguity requires information not otherwise
  nearby; encode units and hazardous state where misuse is plausible; name
  behavior, not circumstance.
- Add a comment only when it supplies intent, contract, context, or mechanics
  the intended reader cannot derive quickly; derive dependent constants in code
  and comment the premise; try extraction before a purpose comment.
- Design APIs from representative client code written before the implementation.

Flow, state, decomposition:

- Use early completion to close cases; judge exits by tracked state, not count;
  never add flags to satisfy a structural rule.
- Add a local when its name is cheaper than re-decoding the expression; prefer
  immutable and short-lived state; never bridge two methods with a temporary
  field.
- Extract when a helper names or isolates a self-contained supporting problem;
  keep a cohesive linear block together; keep semantic stages independent of
  runtime calls and allocations.
- Two named operations beat a flag argument; options with stable defaults live
  in object state.

Less code, evidence, performance:

- Remove code by narrowing requirements or reusing established tools, preserving
  every real constraint; start with the simplest reusable composition, measure,
  and specialize only the bottleneck; ignore small efficiencies ~97% of the time
  and never skip the measured 3%.
- Write tests as focused behavioral explanations; invest by defect cost, not a
  coverage target; put each assumption at its owning level (types, one boundary
  check, invariants); preserve every debugging discovery as a durable artifact;
  seek disconfirmation with hostile combinations.
- For every resource bound, state who is favored after exhaustion; accept more
  code or bounded approximation when it makes required tradeoffs legible.

Objects, contracts, dependencies:

- Give every mutable invariant, transaction, and resource one owner; tell that
  owner the goal; query freely where information is the contract.
- Hide decisions, not merely fields; keep public surfaces no larger than
  clients' cohesive needs and deep enough that representations change locally.
- Keep strong connascence inside one boundary; across distance prefer names,
  types, values, versions, and injected identities; manage coupling, never
  pretend to eliminate it.
- Policy owns the ports it needs; UI, persistence, vendors, and frameworks adapt
  to them; keep high branch complexity away from dependency complexity when a
  functional core can express the decisions.
- Extend along demonstrated variation: composition for independent axes;
  inheritance only for a documented behavioral subtype or fixed Template Method
  workflow; verify substitutability semantically (contracts, exceptions,
  invariants, history under aliasing), not by signature.
- Construction is separate from use: a composition root or factory selects
  concrete types; an object that uses a collaborator does not choose it.
- A class must pay rent (persistent state plus protecting behavior, identity,
  lifecycle, or role); otherwise use a function, dataclass, or module.

Abstraction economics:

- Start shameless green; let differences reveal the abstraction via flocking;
  when caller flags accumulate, inline, prune, and re-extract; factor knowledge
  (one fact forcing all copies to change), never accidental text.
- Close the change axes with evidence they vary; leave the rest consciously
  open; treat every heuristic as a tripwire requiring justification, never a
  law.

Literate practice:

- Let the human argument determine narrative order; pay for tangling only when
  reader order materially differs from machine order; below that, source-order
  documentation and precise contracts suffice.
- Start explanation from the concept removing the most uncertainty -- usually
  the data.
- Match narrative depth to proof burden; give each fact one authority; generate
  navigation from the maintained source.
- In executable documents, make result mode, session state, expansion, and
  snapshot-vs-producer explicit; separate parsing, evaluation, and rendering;
  restart and rerun before treating output as evidence.
- Name the reproducibility claim; verify by deleting derived outputs and
  rebuilding in a fresh declared environment; key caches from dependency
  manifests.
- Freeze observable contracts users depend on; name incompatible successors;
  keep source re-editable through explicit variants.
- Study complete programs by hypothesis-driven investigation; judge the
  explanation and the explained engineering independently.

The governing test remains: choose the form that lets a capable future reader
understand and safely change the required behavior in the least total time.
