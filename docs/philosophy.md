# Offloading, not surrender

**Bottom line up front:** the failure mode of AI coding isn't bad code. It's
surrendering your proof standard. When you stop defining what must hold and
accept whatever the author hands back because it "looks done," your accuracy
starts tracking the model's. I built kew so that handing work to an agent
produces an independently verified artifact governed by your policy, your
invariants, and your proof standard — never the author's word.

When an agent hands you a diff that compiles, passes the tests it wrote, and
looks done, the cheapest thing your brain can do is accept it. Do that enough
and something measurable happens: your accuracy starts tracking the model's.
When it's right, you're right. When it's wrong (and it will be), you're wrong
with it, and you feel just as confident either way.

Most tools blur a line here, so it's worth naming both sides of it.

**Cognitive offloading** is handing off the *how* while you keep judgment over
the *what* and the *proof*. You own the specification, the invariants, the risk
policy, and the verification standard — the way you offload arithmetic to a
calculator while checking the units, bounds, and equations that govern the
result.

**Cognitive surrender** is when you stop owning the contract at all and ratify
the model's output. Skimming a 1,500-line diff you didn't really trace and
clicking Approve is surrender. Letting an agent weaken its own assertions,
lower its property-test search budget, or merge without independent proof is
surrender. Wharton researchers who
[named the term](https://addyosmani.com/blog/cognitive-surrender/) measured the
cost: with an AI assistant, accuracy rose 25 points when it was right and fell
15 when it wasn't, and confidence climbed regardless. Addy Osmani calls the
residue **comprehension debt**: code living in your system whose behavior no
person or proof actually guarantees, compounding quietly until the day it
fails.

His sharpest point is the one that matters for a tool: **the posture matters
more than the tool.** Take two engineers with the same model, one offloading
and one surrendering. The difference isn't who reads more lines of boilerplate
diff — it's who owns the invariants, the risk policy, and the evidence.

And posture isn't only willpower, because **tools are built to encourage one
posture or the other.** Agents that edit their own tests to get green. Agents
that merge on their own verdict. "Looks done" as an exit criterion. These
optimize for frictionless acceptance; by design, they are surrender machines.
Asking people to summon discipline against a tool built for the opposite is a
losing bet.

## kew takes the other side of that bet

I've spent fifteen years building data and AI systems in industries where a
wrong answer costs real money: pharma, consumer finance and insurance. A rule
kew is built on will be familiar to anyone from that world: **the author of a
change does not approve it, and a change never defines its own proof.** With
kew the author is an agent, and kew treats it as an untrusted author.

Human line-by-line code review of every routine diff does not scale to
autonomous agents, and example-heavy unit tests written by the same author are
weak proof. Judgment moves up a level — to the **policy, the invariants, the
end-to-end behavior, and the proof standard**:

- **Own the policy and risk boundary.** You decide what is routine, what is
  protected (`[epic] merge_gate_paths`, formal specs, security boundaries), and
  which proof gates every class of change must satisfy.
- **Test invariants and real boundaries, not mocked examples.** Static/type
  contracts, real-boundary E2E journeys, Hypothesis property and stateful
  invariants, held-out base tests, and machine-checked formal contracts scale
  where hand-read unit tests break down.
- **Independent verification, never self-certification.** The host rebuilds
  commits outside the agent's checkout, runs the base branch's tests, flags
  weakened assertions, weakened Hypothesis strategies, or formal proof escapes
  (`sorry` / `axiom` / modified contracts), and binds every verdict and signed
  receipt to the exact commit SHA.
- **Explicit release authority.** Critical, gate-touching, or spec-modifying
  changes always hold for a human decision. Routine changes can graduate to an
  operator-signed standing merge rule only when every required proof gate is
  green on that exact head.
- **Approval gates and a kill switch.** Spend or risk past a threshold *holds*
  for a person, and [`kew stop`](cli/stop.md) halts the fleet. Control is never
  theoretical.
- **A Flight Recorder, wait-time telemetry, and a tamper-evident audit log.**
  Each run records its evidence, where work waited, and how each model performs
  on clean merges — not just raw merge count.

None of this is bureaucracy. It's the machinery that keeps a person in the
deciding seat without trapping them in line-by-line diff review. The test I
hold each part of kew to is one question: *whose standard of proof does this
merge reflect?* With kew, the answer stays **yours**.

**Offload the work. Keep the judgment.**

---

*Further reading: Shaw & Nave, "Thinking - Fast, Slow, and Artificial: How AI is Reshaping Human Reasoning and the Rise of Cognitive Surrender" (The Wharton School); Addy Osmani, ["Cognitive Surrender"](https://addyosmani.com/blog/cognitive-surrender/).*
