package local.ac8.mobile

import android.media.*
import android.os.Build
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothStatusCodes
import android.content.Context

internal val mediaAttrs:AudioAttributes = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build()

internal enum class SpeakerBed(val label:String,val mask:Int,val wave:Int) {
    Surround71("7.1",AudioFormat.CHANNEL_OUT_7POINT1_SURROUND,0x63f),
    Surround51("5.1",AudioFormat.CHANNEL_OUT_5POINT1,0x3f),
    Side51("5.1",AudioFormat.CHANNEL_OUT_FRONT_LEFT or AudioFormat.CHANNEL_OUT_FRONT_RIGHT or
        AudioFormat.CHANNEL_OUT_FRONT_CENTER or AudioFormat.CHANNEL_OUT_LOW_FREQUENCY or
        AudioFormat.CHANNEL_OUT_SIDE_LEFT or AudioFormat.CHANNEL_OUT_SIDE_RIGHT,0x60f),
    Stereo("2.0",AudioFormat.CHANNEL_OUT_STEREO,3)
}

internal data class PcmSpec(val bed:SpeakerBed,val encoding:Int,val spatial:Boolean=false) {
    val floating get()=encoding==AudioFormat.ENCODING_PCM_FLOAT
    val frameBytes get()=Integer.bitCount(bed.mask)*when(encoding){
        AudioFormat.ENCODING_PCM_16BIT->2;AudioFormat.ENCODING_PCM_24BIT_PACKED->3;else->4}
    val precision get()=when(encoding){
        AudioFormat.ENCODING_PCM_16BIT->"PCM16";AudioFormat.ENCODING_PCM_24BIT_PACKED->"PCM24"
        AudioFormat.ENCODING_PCM_32BIT->"PCM32";else->"Float32"}
    fun format():AudioFormat=AudioFormat.Builder().setSampleRate(48000).setChannelMask(bed.mask).setEncoding(encoding).build()
    fun open():AudioTrack {
        val size=AudioTrack.getMinBufferSize(48000,bed.mask,encoding)
        require(size>0)
        val attrs=if(Build.VERSION.SDK_INT>=32 && !spatial) AudioAttributes.Builder(mediaAttrs)
            .setSpatializationBehavior(AudioAttributes.SPATIALIZATION_BEHAVIOR_NEVER).build() else mediaAttrs
        val track=AudioTrack.Builder().setAudioAttributes(attrs).setAudioFormat(format())
            .setTransferMode(AudioTrack.MODE_STREAM).setBufferSizeInBytes(maxOf(4096*frameBytes,size*2)).build()
        if(track.state!=AudioTrack.STATE_INITIALIZED){track.release();error("无法建立 PCM 输出")}
        return track
    }
}

private fun connection(type:Int)=when(type){
    AudioDeviceInfo.TYPE_BLUETOOTH_A2DP->"经典蓝牙 A2DP"
    AudioDeviceInfo.TYPE_BLE_HEADSET,AudioDeviceInfo.TYPE_BLE_SPEAKER,AudioDeviceInfo.TYPE_BLE_BROADCAST->"蓝牙 LE Audio"
    AudioDeviceInfo.TYPE_BLUETOOTH_SCO->"蓝牙通话"
    AudioDeviceInfo.TYPE_HDMI,AudioDeviceInfo.TYPE_HDMI_ARC,AudioDeviceInfo.TYPE_HDMI_EARC->"HDMI"
    AudioDeviceInfo.TYPE_USB_DEVICE,AudioDeviceInfo.TYPE_USB_HEADSET,AudioDeviceInfo.TYPE_USB_ACCESSORY->"USB"
    AudioDeviceInfo.TYPE_BUILTIN_SPEAKER,AudioDeviceInfo.TYPE_BUILTIN_EARPIECE->"手机扬声器"
    AudioDeviceInfo.TYPE_WIRED_HEADSET,AudioDeviceInfo.TYPE_WIRED_HEADPHONES->"有线耳机"
    else->"系统音频设备"
}

internal data class OutputCaps(val device:String,val reported:String,val virtual:String,val choices:List<PcmSpec>) {
    fun candidates(layout:String,precision:String):List<PcmSpec> {
        val limit=when(layout){"5.1"->6;"2.0"->2;else->8}
        val ranked=choices.filter { Integer.bitCount(it.bed.mask)<=limit }
            .sortedWith(compareBy<PcmSpec> { it.bed==SpeakerBed.Stereo }.thenBy { it.spatial }
                .thenByDescending { Integer.bitCount(it.bed.mask) }
                .thenBy { it.precision!=precision && precision!="自动" }.thenBy { pcmFormats.indexOf(it.encoding) })
        val fallback=(if(precision=="PCM16")fallbackStereo.reversed() else fallbackStereo)
        return (ranked+fallback).distinct()
    }
}

private val pcmFormats=listOf(AudioFormat.ENCODING_PCM_FLOAT,AudioFormat.ENCODING_PCM_32BIT,
    AudioFormat.ENCODING_PCM_24BIT_PACKED,AudioFormat.ENCODING_PCM_16BIT).filter {
        Build.VERSION.SDK_INT>=31 || it==AudioFormat.ENCODING_PCM_FLOAT || it==AudioFormat.ENCODING_PCM_16BIT }
private val fallbackStereo=listOf(AudioFormat.ENCODING_PCM_FLOAT,AudioFormat.ENCODING_PCM_16BIT).map { PcmSpec(SpeakerBed.Stereo,it) }

private fun physicalConfigs(dev:AudioDeviceInfo, direct:List<AudioProfile> = emptyList()):List<PcmSpec>{
    val classic=dev.type==AudioDeviceInfo.TYPE_BLUETOOTH_A2DP || dev.type==AudioDeviceInfo.TYPE_BLUETOOTH_SCO
    val advertised=if(Build.VERSION.SDK_INT>=31)dev.audioProfiles+direct else emptyList()
    return SpeakerBed.entries.flatMap { bed->pcmFormats.map { PcmSpec(bed,it) } }.filter { spec->
        (!classic || spec.bed==SpeakerBed.Stereo) && if(advertised.isNotEmpty())advertised.any { p->
            p.encapsulationType==AudioProfile.AUDIO_ENCAPSULATION_TYPE_NONE &&
                p.format==spec.encoding && (p.sampleRates.isEmpty() || 48000 in p.sampleRates) && spec.bed.mask in p.channelMasks
        } else spec.bed.mask in dev.channelMasks && spec.encoding in dev.encodings &&
            (dev.sampleRates.isEmpty() || 48000 in dev.sampleRates)
    }
}

private fun describe(configs:List<PcmSpec>)=configs.groupBy { it.bed.label }.entries.joinToString("；"){(layout,specs)->
    layout+" "+specs.map { it.precision }.distinct().joinToString("/")
}.ifEmpty{"未报告具体格式"}

internal fun bluetoothReport(context:Context):String{
    val adapter=context.getSystemService(BluetoothManager::class.java)?.adapter
    val le=if(Build.VERSION.SDK_INT>=33 && adapter!=null) runCatching {adapter.isLeAudioSupported}.getOrNull() else null
    val support=when(le){BluetoothStatusCodes.FEATURE_SUPPORTED->"本机支持 LE Audio"
        BluetoothStatusCodes.FEATURE_NOT_SUPPORTED->"本机未支持 LE Audio";else->"本机 LE Audio 能力未知"}
    val devices=context.getSystemService(AudioManager::class.java).getDevices(AudioManager.GET_DEVICES_OUTPUTS)
        .filter{it.type in listOf(AudioDeviceInfo.TYPE_BLE_HEADSET,AudioDeviceInfo.TYPE_BLE_SPEAKER,
            AudioDeviceInfo.TYPE_BLE_BROADCAST,AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,AudioDeviceInfo.TYPE_BLUETOOTH_SCO)}
    return (listOf(support)+devices.map { it.productName.toString()+" · "+connection(it.type)+" · "+describe(physicalConfigs(it)) }
        .ifEmpty { listOf("未连接蓝牙音频设备") }).joinToString("\n")
}

internal fun queryOutput(manager:AudioManager,routed:AudioDeviceInfo?=null):OutputCaps {
    val policy=if(Build.VERSION.SDK_INT>=33)manager.getAudioDevicesForAttributes(mediaAttrs) else emptyList()
    val devices=if(routed!=null)listOf(routed) else policy
    val title=devices.joinToString(" + "){it.productName.toString()+" · "+connection(it.type)}.ifEmpty{"等待系统路由"}
    val pcm=listOf(AudioFormat.ENCODING_PCM_FLOAT,AudioFormat.ENCODING_PCM_16BIT)
    val direct=if(Build.VERSION.SDK_INT>=33 && devices.size==1 && policy.singleOrNull()?.id==devices[0].id)
        manager.getDirectProfilesForAttributes(mediaAttrs) else emptyList()
    val profiles=devices.map { physicalConfigs(it,direct) }
    val physical=profiles.firstOrNull().orEmpty().filter { option->profiles.all {option in it} }
    val headphones=devices.size==1 && devices[0].type in listOf(AudioDeviceInfo.TYPE_BLE_HEADSET,
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,AudioDeviceInfo.TYPE_WIRED_HEADSET,AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
        AudioDeviceInfo.TYPE_USB_HEADSET)
    val spatializer=if(Build.VERSION.SDK_INT>=33 && headphones)manager.spatializer else null
    val virtual=if(Build.VERSION.SDK_INT>=33 && spatializer!=null && spatializer.isAvailable && spatializer.isEnabled)
        SpeakerBed.entries.filter { it!=SpeakerBed.Stereo }.flatMap { bed->pcm.map { PcmSpec(bed,it,true) } }
            .filter { spatializer.canBeSpatialized(mediaAttrs,it.format()) } else emptyList()
    val reported=describe(physical)
    val virtualInfo=when {
        virtual.isNotEmpty()->"系统空间音频可接收 "+virtual.map { it.bed.label }.distinct().joinToString(" / ")
        Build.VERSION.SDK_INT>=33 && spatializer!=null && spatializer.isAvailable && !spatializer.isEnabled->"系统空间音频已关闭"
        else->"系统未报告可用的耳机空间化"
    }
    return OutputCaps(title,reported,virtualInfo,(physical+virtual).distinct())
}
