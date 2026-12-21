plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

android {
    namespace = "com.beatvault.android"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.beatvault.android"
        minSdk = 24
        targetSdk = 35
        versionCode = 185
        versionName = "1.7.10"

        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"

        ndk {
            abiFilters.addAll(listOf("armeabi-v7a", "arm64-v8a", "x86_64"))
        }
    }

    val keystorePath = System.getenv("BEATVAULT_KEYSTORE_PATH")?.takeIf { it.isNotBlank() }
    val keystorePassword = System.getenv("BEATVAULT_KEYSTORE_PASSWORD")?.takeIf { it.isNotBlank() }
    val keyAliasName = System.getenv("BEATVAULT_KEY_ALIAS")?.takeIf { it.isNotBlank() }
    val keyAliasPassword = System.getenv("BEATVAULT_KEY_PASSWORD")?.takeIf { it.isNotBlank() }
    val keystoreType = System.getenv("BEATVAULT_KEYSTORE_TYPE")?.takeIf { it.isNotBlank() } ?: "PKCS12"
    val hasReleaseSigning = keystorePath != null &&
        keystorePassword != null &&
        keyAliasName != null &&
        keyAliasPassword != null &&
        file(keystorePath).exists()

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(keystorePath!!)
                storePassword = keystorePassword
                storeType = keystoreType
                keyAlias = keyAliasName
                keyPassword = keyAliasPassword
                enableV1Signing = true
                enableV2Signing = true
                enableV3Signing = true
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
        debug {
            applicationIdSuffix = ".debug"
            isDebuggable = true
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        jniLibs {
            useLegacyPackaging = true
        }
        resources {
            excludes += setOf("META-INF/LICENSE*", "META-INF/NOTICE*")
        }
    }
}

chaquopy {
    defaultConfig {
        version = "3.11"
        val envPy = System.getenv("CHAQUOPY_BUILD_PYTHON")
        if (!envPy.isNullOrBlank()) {
            buildPython(envPy)
        }
        pip {
            install("yt-dlp>=2026.12.12")
            install("mutagen>=1.47.0")
            install("requests>=2.31.0")
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("androidx.media:media:1.7.0")

    // Maintained FFmpegKit audio package (API 35 + 16KB page-size compliant, includes libmp3lame, flac, opus)
    implementation("dev.ffmpegkit-maintained:ffmpeg-kit-audio:8.1.9")

    testImplementation("junit:junit:4.13.2")
}
