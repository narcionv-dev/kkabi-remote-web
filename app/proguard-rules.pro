# 기본 규칙만 둔다. minify는 쓰지 않지만(향후 대비) JNI가 부르는 클래스는 유지한다.
-keepclassmembers class com.kkabi.remoteweb.** { *; }

# 원격 토렌트 엔진(libtorrent4j) — SWIG JNI 진입점과 래퍼 클래스가 리플렉션처럼 쓰이므로 유지한다.
-keep class org.libtorrent4j.swig.libtorrent_jni { *; }
-keep class org.libtorrent4j.** { *; }
-keepclassmembers class org.libtorrent4j.** { *; }
-dontwarn org.libtorrent4j.**
