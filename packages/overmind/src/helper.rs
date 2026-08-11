pub fn print_colorful() {
    // ANSI escape codes: \x1b[<code>m sets a style, \x1b[0m resets it.
    println!(
        "\x1b[31mH\x1b[33me\x1b[32ml\x1b[36ml\x1b[34mo \x1b[35mfrom \x1b[1;32movermind\x1b[0m \x1b[1;35min color!\x1b[0m"
    );
}
