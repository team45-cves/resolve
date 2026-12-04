#include <stdio.h>

// Reads through a NULL pointer (CWE-476). Built with
// `resolvecc -fcve-assert vulnerabilities.json`, CVEAssert guards the read and
// the program finishes; with the protection turned off it crashes.
int main(int argc, char *argv[]) {
    printf("Hello, UB!\n");
    int r = *(int*)0x0; // guaranteed segfault without the protection
    printf("Oh, I didn't crash?\n");
    return 0;
}
