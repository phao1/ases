# Addendum to task 27 — facts measured on a networked machine (2026-12-08)

1. The official Jackson recipe no longer builds anywhere outside the official Docker images: it rewrites the version to `X.Y.Z-SNAPSHOT`s whose parent POM `com.fasterxml.jackson:jackson-base` was only on OSSRH snapshots, now shut down (404).
   Working rule, verified with jackson-core 1309 (JDK 8, Maven 3.9.9, `mvn -B -ntp clean test -Dmaven.test.skip=false -DfailIfNoTests=false`, 1400 tests, BUILD SUCCESS, 71 s):
   leave the project version alone and change only the `<parent>` `<version>` from `X-SNAPSHOT` to the release `X`. `X` exists on Maven Central for 64 of the 65 Jackson tasks (all jackson-base `2.13.5 … 2.18.0`, incl. `2.15.0-rc2/rc3`, `2.16.0-rc1`). The exception is jackson-core 566 (parent 3.0.0-SNAPSHOT): mark it unsupported with that reason.
   Parents which are already releases (jackson-parent 2.5, 2.7, 2.9…, jackson-base 2.9.5, 2.16.0) stay. Apply this instead of the official `sed`; document the deviation in the recipe and in `docs/12`.
   Some databind/dataformat-xml builds may then resolve `jackson-core`/`jackson-annotations` releases `X` through `${jackson.version.*}`; explicit `*-SNAPSHOT` dependencies of those artifacts (not the project's own version) need the same rewrite. `ases msb validate` decides which tasks count.
2. surefire 3.x prints `Time elapsed: 0.018 s -- in com.x.Y`; failing classes print `<<< FAILURE! -- in`, `<<< ERROR!`. The names recorded in the dataset must still match.
3. Local mirrors exist at `~/.cache/ases/msb/git/{jackson-core,jackson-databind,jackson-dataformat-xml,gson,fastjson2,mockito,jib}.git` (bare). Dataset files are at `~/.cache/ases-msb/`. JDK 21 is now also in `~/.cache/ases-java/jdk/21`.
   Make `ases msb fetch --from ~/.cache/ases-msb` and existing mirrors work without re-downloading, and allow fetching only some repos.
