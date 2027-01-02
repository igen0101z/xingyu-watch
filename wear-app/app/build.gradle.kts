import java.util.Properties

plugins {
    id("com.android.application")
}

// Security (R3 / #11): Intent-based Gateway/token overrides are OFF by default even in debug builds.
// Pass `-PallowIntentOverrides=true` explicitly only when provisioning a fresh watch over ADB.
val allowIntentOverrides = (project.findProperty("allowIntentOverrides")?.toString()?.toBooleanStrictOrNull()) ?: false

// Optional Release signing config (read from local.properties or environment; never committed to git).
val localProps = Properties().apply {
    val lpFile = rootProject.file("local.properties")
    if (lpFile.isFile) lpFile.inputStream().use { load(it) }
}
fun optProp(name: String): String =
    (localProps.getProperty(name) ?: System.getenv(name) ?: "").trim()

val releaseStoreFile = optProp("WATCHBOT_STORE_FILE")
val releaseStorePassword = optProp("WATCHBOT_STORE_PASSWORD")
val releaseKeyAlias = optProp("WATCHBOT_KEY_ALIAS")
val releaseKeyPassword = optProp("WATCHBOT_KEY_PASSWORD")
val hasReleaseSigning = releaseStoreFile.isNotEmpty() &&
    file(releaseStoreFile).isFile &&
    releaseStorePassword.isNotEmpty() &&
    releaseKeyAlias.isNotEmpty() &&
    releaseKeyPassword.isNotEmpty()

android {
    namespace = "com.watchbot.wear"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.watchbot.wear"
        minSdk = 30
        targetSdk = 36
        versionCode = 7 // one more with every release: a watch does not install a lower one over a higher one
        versionName = "0.9.2" // the same as __version__ in gateway/app/__init__.py. When the app was changed: also WATCH_APP there

        buildConfigField("boolean", "ALLOW_INTENT_OVERRIDES", allowIntentOverrides.toString())
        // Empty by default (C-17): fresh watches go through 6-digit pairing instead of a hardcoded LAN IP
        buildConfigField("String", "DEFAULT_GATEWAY_URL", "\"\"")
    }

    testOptions {
        unitTests.isReturnDefaultValues = true // what is only on a watch gives nothing instead of an error, android.util.Log included
    }

    buildFeatures {
        buildConfig = true
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(releaseStoreFile)
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
            )
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.health:health-services-client:1.1.0")
    implementation("com.google.guava:listenablefuture:1.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.1")

    testImplementation("junit:junit:4.13.2")
}
