package com.kkabi.remoteweb.relay

import android.content.Context
import android.content.SharedPreferences
import android.util.Log
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/**
 * Bearer 토큰 보관소.
 *
 * 원문은 여기에만 있고, 다른 계층에는 "설정됨" 여부만 넘긴다.
 * 실제 저장은 [EncryptedSecretStore](Android Keystore 기반 `EncryptedSharedPreferences`)가 맡고,
 * Keystore를 쓸 수 없는 기기·테스트에서는 [InMemorySecretStore]로 떨어진다(이 경우 앱을 끄면 사라진다).
 */
interface SecretStore {
    val backend: String
    fun getToken(): String?
    fun setToken(token: String?)
}

/** 테스트·폴백용. 디스크에 남기지 않는다. */
class InMemorySecretStore : SecretStore {

    @Volatile
    private var token: String? = null

    override val backend: String = "memory"

    override fun getToken(): String? = token

    override fun setToken(token: String?) {
        this.token = token?.trim()?.takeIf { it.isNotEmpty() }
    }
}

/** Android Keystore로 암호화한 SharedPreferences. */
class EncryptedSecretStore(context: Context) : SecretStore {

    private val prefs: SharedPreferences

    init {
        val masterKey = MasterKey.Builder(context.applicationContext)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        prefs = EncryptedSharedPreferences.create(
            context.applicationContext,
            FILE_NAME,
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    }

    override val backend: String = "encrypted"

    override fun getToken(): String? = prefs.getString(KEY_TOKEN, null)

    override fun setToken(token: String?) {
        val value = token?.trim()?.takeIf { it.isNotEmpty() }
        prefs.edit().apply {
            if (value == null) remove(KEY_TOKEN) else putString(KEY_TOKEN, value)
        }.apply()
    }

    private companion object {
        const val FILE_NAME = "relay_secrets"
        const val KEY_TOKEN = "relay_token"
    }
}

object SecretStoreFactory {

    @Volatile
    private var store: SecretStore? = null

    fun get(context: Context): SecretStore {
        store?.let { return it }
        return synchronized(this) {
            store ?: create(context).also { store = it }
        }
    }

    /** 테스트에서 갈아 끼우기 위한 진입점. */
    fun override(store: SecretStore?) {
        this.store = store
    }

    private fun create(context: Context): SecretStore = try {
        EncryptedSecretStore(context)
    } catch (t: Throwable) {
        // Keystore 손상·미지원 기기: 앱은 살리되 토큰은 메모리에만 둔다.
        Log.w(TAG, "암호화 저장을 쓸 수 없어 메모리 저장으로 대체합니다: ${t.javaClass.simpleName}")
        InMemorySecretStore()
    }

    private const val TAG = "RelaySecretStore"
}
