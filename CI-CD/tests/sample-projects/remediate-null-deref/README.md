# remediate-null-deref

C program that reads through a NULL pointer (CWE-476), adapted from RESOLVE's `examples/remediation`.

| | |
|---|---|
| Source | `main.c` |
| Vulnerabilities | `vulnerabilities.json`: one entry, `CVE-TEST-0001` (a made-up ID), CWE-476 in `main` |
| Tests | The `remediate` action turns the protection off and back on |

Build it with CVEAssert:

```sh
resolvecc main.c -o app -fcve-assert vulnerabilities.json
```

| Binary | Expected when run |
|---|---|
| As built (protection on) | Prints `Oh, I didn't crash?`, exit code 0 |
| After `remediate` with `enable: false` | Segmentation fault, exit code 139 |
| After `remediate` with `enable: true` | Prints `Oh, I didn't crash?`, exit code 0 |

Build without optimization (the default): at higher levels the compiler may remove the NULL read.
