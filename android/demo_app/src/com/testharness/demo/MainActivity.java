package com.testharness.demo;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.net.HttpURLConnection;
import java.net.URL;

/**
 * A small target app for the test harness. Every control has stable visible text and a
 * content description, so tests can find it without coordinates.
 *
 * - "Count: N" survives process death through saved instance state, and is reset by force-stop.
 * - "Load data" needs the internet: it shows "Data: online" or "Error: no internet".
 * - Buttons start/stop a foreground service (with a notification) and a background service.
 */
public class MainActivity extends Activity {
    private int count;
    private TextView countView;
    private TextView dataView;
    private TextView statusView;
    private final Handler main = new Handler(Looper.getMainLooper());

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        count = saved != null ? saved.getInt("count", 0) : 0;

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (24 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad * 2, pad, pad);

        TextView title = label("Harness Demo", 26);
        countView = label("", 22);
        dataView = label("Data: not loaded", 18);
        statusView = label(saved != null ? "Status: restored" : "Status: fresh start", 18);
        root.addView(title);
        root.addView(countView);
        root.addView(dataView);
        root.addView(statusView);

        root.addView(button("Increment", () -> { count++; renderCount(); }));
        root.addView(button("Load data", this::loadData));
        root.addView(button("Start foreground service", () -> startForegroundService(
                new Intent(this, SyncForegroundService.class))));
        root.addView(button("Stop foreground service", () -> stopService(
                new Intent(this, SyncForegroundService.class))));
        root.addView(button("Start background service", () -> startService(
                new Intent(this, BackgroundWorkService.class))));
        root.addView(button("Stop background service", () -> stopService(
                new Intent(this, BackgroundWorkService.class))));

        setContentView(root);
        renderCount();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        out.putInt("count", count);
    }

    private void renderCount() {
        countView.setText("Count: " + count);
        countView.setContentDescription("Count: " + count);
    }

    private void loadData() {
        dataView.setText("Data: loading");
        new Thread(() -> {
            String result;
            try {
                HttpURLConnection c = (HttpURLConnection) new URL("https://www.google.com/generate_204").openConnection();
                c.setConnectTimeout(4000);
                c.setReadTimeout(4000);
                int code = c.getResponseCode();
                c.disconnect();
                result = code == 204 ? "Data: online" : "Error: server returned " + code;
            } catch (Exception e) {
                result = "Error: no internet";
            }
            final String text = result;
            main.post(() -> { dataView.setText(text); dataView.setContentDescription(text); });
        }).start();
    }

    private TextView label(String text, int sp) {
        TextView v = new TextView(this);
        v.setText(text);
        v.setTextSize(sp);
        v.setContentDescription(text);
        v.setPadding(0, 8, 0, 8);
        return v;
    }

    private Button button(String text, Runnable onClick) {
        Button b = new Button(this);
        b.setText(text);
        b.setContentDescription(text);
        b.setAllCaps(false);
        b.setOnClickListener(v -> onClick.run());
        return b;
    }
}
