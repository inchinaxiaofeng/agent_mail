# Keep kotlinx.serialization generated serializers for data classes
-keepattributes *Annotation*, InnerClasses
-dontnote kotlinx.serialization.AnnotationsKt

-keepclassmembers class kotlinx.serialization.json.** {
    *** Companion;
}
-keepclasseswithmembers class kotlinx.serialization.json.** {
    kotlinx.serialization.KSerializer serializer(...);
}
-keep,includedescriptorclasses class com.agentmail.android.data.**$$serializer { *; }
-keepclassmembers class com.agentmail.android.data.** {
    *** Companion;
}
-keepclasseswithmembers class com.agentmail.android.data.** {
    kotlinx.serialization.KSerializer serializer(...);
}
-keep,includedescriptorclasses class com.agentmail.android.ota.**$$serializer { *; }
-keepclassmembers class com.agentmail.android.ota.** {
    *** Companion;
}
-keepclasseswithmembers class com.agentmail.android.ota.** {
    kotlinx.serialization.KSerializer serializer(...);
}
-keepclassmembers class com.agentmail.android.bridge.** {
    @android.webkit.JavascriptInterface <methods>;
}
