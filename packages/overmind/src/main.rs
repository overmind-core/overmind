use math::print_hello_world;
use overmind::add;
use overmind::helper::print_colorful;

fn main() {
    print_hello_world();
    println!("Hello, world!");
    println!("2 + 2 = {}", add(2, 2));
    print_colorful();
}
