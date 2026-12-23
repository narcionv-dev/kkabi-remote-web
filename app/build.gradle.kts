import java.io.File

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// ---------------------------------------------------------------------------
// 고정 서명 키 (선택)
//
// CI(GitHub Actions)에서는 Secrets 4개를 환경변수로 받아 release 서명을 쓴다.
//   KEYSTORE_BASE64 → 워크플로가 파일로 풀어 KEYSTORE_PATH 로 넘긴다
//   KEYSTORE_PASSWORD, KEY_ALIAS, KEY_PASSWORD
// 넷 중 하나라도 없거나 키스토어 파일이 없으면 **기존처럼 debug 서명으로 폴백**한다.
// 키스토어·비밀번호는 저장소에 커밋하지 않는다(.gitignore: *.jks, *.keystore, /keystore/).
// ---------------------------------------------------------------------------
val releaseKeystorePath: String? = (System.getenv("KEYSTORE_PATH") ?: System.getenv("KEYSTORE_FILE"))
    ?.trim()
    ?.takeIf { it.isNotEmpty() }
val releaseStorePassword: String? = System.getenv("KEYSTORE_PASSWORD")?.takeIf { it.isNotEmpty() }
val releaseKeyAlias: String? = System.getenv("KEY_ALIAS")?.takeIf { it.isNotEmpty() }
val releaseKeyPassword: String? = System.getenv("KEY_PASSWORD")?.takeIf { it.isNotEmpty() }

val hasReleaseSigning: Boolean = releaseKeystorePath != null &&
    File(releaseKeystorePath).isFile &&
    releaseStorePassword != null &&
    releaseKeyAlias != null &&
    releaseKeyPassword != null

android {
    namespace = "com.kkabi.remoteweb"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.kkabi.remoteweb"
        minSdk = 26
        targetSdk = 35
        versionCode = 11
        versionName = "0.8.1"

        ndk {
            // 원격 토렌트(libtorrent4j) 네이티브: 공기계 호환을 위해 64비트·32비트 ARM 두 ABI를 단일 APK에 넣는다.
            abiFilters += listOf("arm64-v8a", "armeabi-v7a")
        }
    }

    signingConfigs {
        // 시크릿이 갖춰진 경우에만 만든다 — 없을 때 이 블록이 빌드를 깨지 않게.
        if (hasReleaseSigning) {
            create("release") {
                storeFile = File(releaseKeystorePath!!)
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
                enableV1Signing = true
                enableV2Signing = true
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            // 고정 서명 키가 있으면 그것으로, 없으면 debug 서명으로 폴백한다(PR 빌드도 항상 설치 가능).
            signingConfig = if (hasReleaseSigning) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    buildFeatures {
        viewBinding = true
    }

    testOptions {
        unitTests.isReturnDefaultValues = true
    }

    packaging {
        resources {
            excludes += "/META-INF/{AL2.0,LGPL2.1}"
        }
        jniLibs {
            // 기본값(false) 유지 — .so를 무압축·16KB 정렬로 저장한다(Android 15 16KB 페이지 호환).
            useLegacyPackaging = false
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    // Bearer 토큰 저장: Android Keystore 기반 EncryptedSharedPreferences
    implementation("androidx.security:security-crypto:1.1.0-alpha06")

    // 원격 토렌트 엔진 — libtorrent4j 2.1.0-38(API 26 지원, MIT/BSD). 래퍼 + ARM 네이티브 jar.
    implementation("org.libtorrent4j:libtorrent4j:2.1.0-38")
    implementation("org.libtorrent4j:libtorrent4j-android-arm64:2.1.0-38")
    implementation("org.libtorrent4j:libtorrent4j-android-arm:2.1.0-38")

    testImplementation("junit:junit:4.13.2")
}
