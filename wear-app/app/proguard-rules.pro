# WatchBot Wear OS R8 / ProGuard rules

# Keep AndroidX Health Services passive data receiver/service entry points
-keep class com.watchbot.wear.sensor.DailyStepsPassiveService { *; }
-keep class com.watchbot.wear.sensor.StepsBootReceiver { *; }

# Suppress benign warnings from OkHttp / Okio optional JDK / Conscrypt references
-dontwarn org.bouncycastle.**
-dontwarn org.conscrypt.**
-dontwarn org.openjsse.**
-dontwarn javax.annotation.**
