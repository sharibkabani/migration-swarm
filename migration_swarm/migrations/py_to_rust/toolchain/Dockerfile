# py-to-rust toolchain: the repos' Python (same base as benchmarks/py_to_rust, so venvs made in either work in both)
# plus a pinned Rust. CARGO_HOME (the crate download cache) lives in the shared cache volume at runtime.
FROM python:3.12-bookworm
ENV RUSTUP_HOME=/opt/rustup
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs -o /tmp/rustup.sh \
 && CARGO_HOME=/opt/cargo sh /tmp/rustup.sh -y --profile minimal --default-toolchain 1.99.0 --no-modify-path \
 && rm /tmp/rustup.sh \
 && ln -s /opt/cargo/bin/* /usr/local/bin/ \
 && chmod -R a+rX /opt/rustup /opt/cargo
# bash -lc resets PATH from /etc/profile, hence the links in /usr/local/bin.
ENV CARGO_HOME=/cache/cargo CARGO_TERM_COLOR=never
