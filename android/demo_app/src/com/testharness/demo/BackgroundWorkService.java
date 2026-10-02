package com.testharness.demo;

import android.app.Service;
import android.content.Intent;
import android.os.IBinder;

/**
 * A plain started (background) service. Since Android 8 the system stops such services once
 * the app is in the background and idle, which tests can trigger with `am make-uid-idle`.
 */
public class BackgroundWorkService extends Service {
    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        return START_NOT_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
