# Motivation for creating [`link`](https://github.com/mnmun/link)

![](./chain.png)

When writing documentation for my projects, I often need to link to information hosted outside that documentation. For example, in the documentation for my [`lazy_tree`](https://github.com/mnmun/lazy_tree) crate, I link to a [comparison of search functions](https://mnmun.github.io/lazy_tree/search/index.html).

The problem is that this page is not part of the crate's documentation and its URL may change, while the link itself is hardcoded in the crate's doc comments. Because those doc comments are published together with the crate on [crates.io](https://crates.io/crates/lazy_tree) and [docs.rs](https://docs.rs/lazy_tree), updating the link in the published documentation would require releasing a new patch version.

[`link`](https://github.com/mnmun/link) was designed for situations like this. Instead of linking to the target URL directly, you put a [`link`](https://github.com/mnmun/link) short URL in your documentation. If the target address changes later, you just update the short link's destination on your own server, without having to release a new version of the crate.

[`link`](https://github.com/mnmun/link) is not intended to be a public service that anyone can use to shorten URLs. It has no user registration and does not allow creating short links without authentication - you need to sign in to the admin web interface or use an API token. Anyone can still follow a short link; only creating and managing links is restricted.

I hope this note helps you decide whether [`link`](https://github.com/mnmun/link) is a good fit for your own needs.
