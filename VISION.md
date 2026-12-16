# Loam's vision

Loam gives anyone a small team of AI agents that are truly theirs, running on a server of their own. It is meant to be a foundation: a small core done extremely well, that people, technical or not, build on and take wherever they want to go. Over time it should get simpler, not bigger, and better at the few things it does.

This page is how Loam is designed and why. Read it before you build anything for Loam, and have your agent read it too. Loam is young, so its edges will move as we learn; the principles should not. The project owner decides Loam's direction.

## The principles

Every part of Loam answers to these:

- **Proactive.** Loam's agents do not only wait to be asked. They notice, wake on their own, and bring you what matters, at a good moment.
- **Well crafted out of the box.** Elegant, smooth and complete the first time you open it, before you change a thing.
- **Malleable.** It starts well made for everyone and becomes yours: how it looks, who your agents are, the apps you use, Loam's own code. You ask, or your agents offer.
- **Yours.** Your agents' character, memory and skills are plain files on your own server. The model is rented and the agent is not: move it to another provider and it stays itself. What you make goes out under your name. Nobody can lock you out, Loam included.
- **Secure and private.** Your data stays with you, and nothing leaves your Loam without your yes.
- **Takes care of itself.** It keeps itself running and up to date. When something breaks, you can see what happened, trace it, fix it yourself or with your agent, and tell us in a tap.

## How agents are designed

An agent in Loam is given what it needs to judge well, and then trusted to:

- **a character:** who it is and what it values, before anything about what it does;
- **full awareness:** everything the system knows that could help it do the best job here, within its reach when it needs it: what each tool does and the data around it, where it is running, for whom, and what is true right now. An agent should never do a poor job for lack of information Loam could have given it, and never be handed guidance that is wrong, stale or out of context;
- **real capability:** the tools, and the permission to use them.

Then the design stops. When to act and how is the agent's judgment.

This is the principle we guard hardest, because it is the easiest to wear away. Every rule added to an agent is a guess about a situation nobody has seen yet. Each one makes a capable agent a little smaller, and that cost is invisible: you never see what it would have done without the rule. So nothing ever argues to remove the rule, and rules pile up. We push the other way, on purpose. A rule earns its place in one of two ways:

- it guards something that must never happen, whatever the context: your privacy, your security, your data, or anything that speaks or spends for you without your yes;
- or real use has shown a failure that judgment could not catch.

When something goes wrong, the first question is what the agent did not know, not what rule it needs.

## A small core, done perfectly

The core is only what everything else stands on:

- **Fast.** Snappy and responsive. Every tap answers at once.
- **Easy to use, and easy to make your own.** Anyone can use it without a manual, on a phone or a desk, and shaping it is as easy as using it.
- **Reliable, and open when it breaks.**
- **Secure and private.**
- **A first hour you choose.** Intuitive, with a path of your own and a default one that teaches you the fundamentals as you go.
- **The fundamentals of agents.** How they remember, run, wake and work together, and how they talk with you.
- **Every provider, seamlessly.** A change that works for one and not the others is unfinished.
- **The seams** where plugins attach.

Everything else belongs in a plugin. The bar for anything new in the core is very high, and we regularly look for what can leave it. Every line of the core runs on every install and is ours to keep working forever, so each one earns its place, and a smaller core is a better one.

## Where everything else goes

1. **A plugin of your own.** It works on your Loam the same day, with nobody's permission. Your agent can build it for you ([docs/plugins.md](docs/plugins.md)).
2. **The Market,** when others would want it too. Share it, and anyone can install it.
3. **A seam in the core,** when several plugins or people keep needing the same thing Loam cannot yet do. The answer then is a place for plugins to attach, not the feature itself. A seam is a promise to every plugin maker that we keep for good, so it starts as an issue.

Being kept out of the core is a decision about where something lives, never a verdict on the work. Most of what makes Loam good for someone will be built by someone other than us.

## Where help goes furthest

- Bugs, with a way to make them happen again.
- Making the core simpler or smaller without losing anything people rely on.
- Speed, measured before and after.
- Anything that makes the first hour clearer.
- Making something work on every provider where it works on only one.
- Giving agents information they were missing.
- A missing seam a plugin needs (an issue first).
